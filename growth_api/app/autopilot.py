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

from . import auth, blognews, blogwriter, connectors, jobs, llm, media, notify, publishing, social
from .auth import ROLE_RANK, audit
from .common import require_admin, require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["autopilot"])

#: Platforms that cannot be drafted from text alone, with the reason. A firing skips them by name
#: rather than filing an item the reviewer could never approve.
NEEDS_MEDIA = {"instagram": "Instagram has no text-only post", "youtube": "YouTube needs a video",
               "tiktok": "TikTok needs a video or photos",
               "pinterest": "every Pinterest pin needs an image or a video"}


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
        fast=True, knowledge="content ideas angles education growth " + " ".join(recent[:5]))
    topic = str(out.get("topic") or "").strip()
    if not topic:
        raise ValueError("The model returned no topic.")
    return topic[:300]


def _pick_topic_with_source(plan: dict, index: int) -> tuple[str, int | None]:
    """Select an eligible approved crypto news story when enabled, else fall back to pool/LLM.

    Any failure in the crypto news subsystem is logged and ignored so existing autopilot plans
    never stop running.
    """
    try:
        from .crypto_news import content_bridge

        chosen = content_bridge.select_autopilot_topic(plan)
        if chosen is not None:
            return chosen
    except Exception:  # noqa: BLE001 - autopilot must keep operating if crypto news fails
        log.exception("crypto_news topic selection failed for plan %s; falling back", plan.get("id"))
    return pick_topic(plan, index), None


# ---------------------------------------------------------------------------------------------
# the sweep (producer) and the handler (worker)
# ---------------------------------------------------------------------------------------------

def _record(plan: dict, status: str, detail: str, *, topic: str = "", angle: str = "",
            item_id: int | None = None, crypto_news_story_id: int | None = None) -> dict:
    return one("""INSERT INTO autopilot_runs (org_id, plan_id, item_id, topic, angle, status,
                                             detail, crypto_news_story_id)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
               (plan["org_id"], plan["id"], item_id, topic[:300], angle, status, detail[:1000],
                crypto_news_story_id))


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


#: What each format needs a destination to accept. `None` means text, which every platform takes
#: except the ones in NEEDS_MEDIA.
FORMAT_KIND = {"text": None, "carousel": "image", "video": "video"}

#: Platforms that are posted by a person from a manual pack (no API exists). They are drafted and
#: approved like any other, but never scheduled: a schedule would only produce a failed publish.
MANUAL_PLATFORMS = frozenset({"whatsapp", "tradingview"})


def accepts(platform: str, fmt: str) -> tuple[bool, str]:
    """Whether a destination on `platform` can take this plan format, and why not."""
    spec = media.PLATFORM_SPECS.get(platform)
    if spec is None:
        return False, f"no limits recorded for {platform}"
    kind = FORMAT_KIND.get(fmt)
    if kind is None:
        if platform in NEEDS_MEDIA:
            return False, f"{NEEDS_MEDIA[platform]} -- use a carousel or video plan"
        return True, ""
    if platform in MANUAL_PLATFORMS:
        # A manual pack carries the text and names the file to attach by hand.
        return True, ""
    if kind not in spec.accepts:
        return False, f"{spec.label} does not take {kind} posts through its API"
    return True, ""


def _usable_destinations(plan: dict) -> tuple[list[dict], list[str]]:
    chosen, skipped = [], []
    for dest_id in plan["destination_ids"] or []:
        dest = social.destination(int(dest_id), plan["org_id"])
        if dest is None:
            skipped.append(f"destination #{dest_id} no longer exists")
            continue
        fmt = plan.get("format") or "text"
        if dest.get("connection_mode") == "manual":
            # Posted by hand: the platform's API limits do not apply, the format list does.
            from . import manualpost
            ok = dest["platform"] in manualpost.FORMAT_PLATFORMS.get(fmt, ())
            why = f"{fmt} is not made for {dest['platform']}"
        else:
            ok, why = accepts(dest["platform"], fmt)
        if not ok:
            skipped.append(f"{dest['destination_name']}: {why}")
        elif dest["status"] not in social.PUBLISHABLE_STATUS:
            skipped.append(f"{dest['destination_name']} is {dest['status']}, not active")
        else:
            chosen.append(dest)
    return chosen, skipped


def _learned_for(dests: list[dict], platform: str) -> str:
    """The feedback loop's playbook for this platform ('' when nothing is learned yet)."""
    org_id = next((int(d["org_id"]) for d in dests if d.get("org_id")), 0)
    if not org_id:
        return ""
    try:
        from . import feedback
        text = feedback.guidance(org_id, platform)[0]
        return f"\n\n{text}" if text else ""
    except Exception:  # noqa: BLE001 - learning never blocks a draft
        return ""


def _draft_all(topic: str, angle: str, dests: list[dict], *, context: str = "",
               fixed: dict | None = None) -> tuple[list[dict], list[str]]:
    """One draft per platform, fanned out to every destination on it.

    `fixed` maps a platform to a ready (title, body, options) triple that needs no model call --
    the YouTube SEO package, the carousel caption -- so the copy the pipeline already paid for is
    used rather than generated twice.
    """
    fixed = fixed or {}
    platforms = [p for p in dict.fromkeys(d["platform"] for d in dests) if p not in fixed]
    drafts: dict = {}
    if platforms:
        with ThreadPoolExecutor(max_workers=min(6, len(platforms))) as pool:
            drafts = {p: (d, err) for p, d, err in pool.map(
                lambda p: _generate(topic + context + _learned_for(dests, p), angle, p),
                platforms)}
    entries, failed = [], []
    for dest in dests:
        platform = dest["platform"]
        if platform in fixed:
            title, body, options = fixed[platform]
        else:
            d, err = drafts[platform]
            if d is None:
                failed.append(f"{dest['destination_name']}: {err}")
                continue
            title, body, options = (d.get("title") or topic), d["body"].strip(), \
                d.get("options") or {}
        entries.append({"destination_id": dest["id"], "platform": platform,
                        "title": str(title)[:300], "body": body,
                        "options": {**_destination_options(platform), **options}})
    return entries, failed


def _news_story_meta(story_id: int, org_id: int) -> dict:
    """The story's category and event type, for choosing the product hook. Org-scoped."""
    from .db import one as _one
    return _one("""SELECT category, event_type, trend_label FROM crypto_news_stories
                    WHERE id = %s AND org_id = %s""", (story_id, org_id)) or {}


def _news_brand_instruction(story_id: int, org_id: int) -> str:
    """The mandatory promotion brief for a news-derived autopilot firing."""
    from . import brand_promotion
    meta = _news_story_meta(story_id, org_id)
    return brand_promotion.instruction_for("text",
                                           category=str(meta.get("category") or ""),
                                           event_type=str(meta.get("event_type") or ""))


def _brand_entries(entries: list[dict], story_id: int | None, org_id: int) -> list[dict]:
    """Guarantee the promotion on every news-derived entry, per platform.

    Autopilot files through `publishing.create_item`, not through Content Studio, so without this
    a news-driven plan would be the one path that could publish an unbranded output -- which
    11.9 forbids explicitly. Applied per entry because each platform has its own copy and its own
    character budget, so one branded entry does not cover the rest.
    """
    if not story_id or not entries:
        return entries
    from . import brand_promotion
    meta = _news_story_meta(story_id, org_id)
    category = str(meta.get("category") or "")
    event_type = str(meta.get("event_type") or "")
    if not brand_promotion.required_for("crypto_news", str(meta.get("trend_label") or "")):
        return entries
    for entry in entries:
        if entry.get("platform") == "blog":
            # The article has its own passage about VyomQuant, and the website adds another. The
            # advertisement text carries an address the website would refuse.
            continue
        try:
            entry["body"], _ = brand_promotion.ensure(
                entry.get("body") or "", "text", entry.get("platform") or "",
                category=category, event_type=event_type)
        except Exception:  # noqa: BLE001 - never lose a draft over its promotion
            log.exception("brand promotion failed for %s on story %s",
                          entry.get("platform"), story_id)
    return entries


def _claim(plan_id: int) -> dict | None:
    """Claim one firing. Guarded by `next_due_at <= now()` so two workers, two ticks or a retry
    cannot fire the same slot twice: only one UPDATE changes the row."""
    return one("""UPDATE autopilot_plans
                     SET last_run_at = now(), run_count = run_count + 1,
                         next_due_at = now() + (168.0 / posts_per_week) * interval '1 hour',
                         updated_at = now()
                   WHERE id = %s AND enabled AND next_due_at <= now() RETURNING *""",
               (plan_id,))


def run_plan(plan_id: int) -> dict:
    """One firing. Returns a summary dict; never raises for an expected refusal."""
    head = one("SELECT one_off FROM autopilot_plans WHERE id = %s", (plan_id,))
    one_off = bool(head and head.get("one_off"))
    # The switch guards *scheduled* spend. A one-off run is a person pressing "generate now"
    # on the pipeline page, which is its own authorisation.
    if not one_off and not enabled():
        return {"skipped": "AUTOPILOT_ENABLED is false"}
    social.register()
    plan = _claim(plan_id)
    if plan is None:
        return {"skipped": "plan is disabled, gone, or already fired for this slot"}
    if one_off:
        q("UPDATE autopilot_plans SET enabled = false, updated_at = now() WHERE id = %s",
          (plan_id,))
    index = plan["run_count"] - 1

    user = _owner_of(plan)
    if user is None:
        _record(plan, "failed", "The plan's creator no longer exists, so there is nobody to file "
                                "the item as. Re-create the plan.")
        return {"failed": "no creator"}

    angle = pick_angle(plan, index)
    chosen, skipped = _usable_destinations(plan)
    # Two articles on one subject compete with each other in search, so a plan that only writes
    # articles never repeats one, and takes news only from stories that qualify as an article.
    article_only = bool(chosen) and all(d["platform"] == "blog" for d in chosen)
    subject = {"type": "explainer", "notes": "", "request_id": None}
    try:
        if article_only:
            story = blognews.next_story(plan)
            if story is None:
                subject = blogwriter.next_subject(plan)
            topic, news_story_id = ((story["primary_title"][:280], story["id"]) if story
                                    else (subject["topic"], None))
        else:
            topic, news_story_id = _pick_topic_with_source(plan, index)
    except Exception as exc:  # noqa: BLE001
        _retry_soon(plan_id)
        _record(plan, "failed", f"Could not choose a topic: {exc}", angle=angle)
        return {"failed": "topic"}

    if not chosen:
        _record(plan, "skipped", "No usable destination. " + "; ".join(skipped), topic=topic,
                angle=angle, crypto_news_story_id=news_story_id)
        return {"skipped": "no usable destination", "reasons": skipped}

    fmt = plan.get("format") or "text"
    if fmt == "video":
        return _start_video(plan, user, topic, angle, skipped, crypto_news_story_id=news_story_id)
    if fmt == "carousel":
        run = _record(plan, "rendering", "Rendering carousel slides on the worker.",
                      topic=topic, angle=angle, crypto_news_story_id=news_story_id)
        jobs.enqueue("autopilot_carousel", {"run_id": run["id"]}, org_id=plan["org_id"],
                     idempotency_key=f"autopilot:carousel:{run['id']}", max_attempts=3)
        return {"status": "rendering", "run_id": run["id"]}

    # A one-off plan created by Content Studio carries the editorial brief in `direction` (044).
    # A scheduled plan leaves it empty, so `topic + ""` is the prompt it has always built.
    context = f"\n\n{plan['direction']}" if (plan.get("direction") or "").strip() else ""
    ready = {}
    if any(d["platform"] == "blog" for d in chosen):
        try:
            news = blognews.load(news_story_id, plan["org_id"]) if news_story_id else None
            article = blogwriter.write(blogwriter.NEWS if news else subject["type"], topic,
                                       f"{subject['notes']}{context}".strip(), news=news)
            ready["blog"] = (article["title"] or topic, article["body"], article["options"])
        except Exception as exc:  # noqa: BLE001 -- the article must not cost the other posts
            chosen = [d for d in chosen if d["platform"] != "blog"]
            skipped.append(f"VyomQuant blog: {str(exc)[:200]}")
    if news_story_id:
        context += "\n\n" + _news_brand_instruction(news_story_id, plan["org_id"])
    entries, failed = _draft_all(topic, angle, chosen, context=context, fixed=ready)
    entries = _brand_entries(entries, news_story_id, plan["org_id"])
    if not entries:
        blogwriter.settle(subject["request_id"], None)
        _retry_soon(plan_id)
        _record(plan, "failed", "No draft could be generated. " + "; ".join(skipped + failed),
                topic=topic, angle=angle, crypto_news_story_id=news_story_id)
        return {"failed": "no drafts", "reasons": failed}
    item, status, detail = _file(plan, user, topic, angle, entries, skipped + failed)
    blogwriter.settle(subject["request_id"], item["id"])
    _record(plan, status, detail, topic=topic, angle=angle, item_id=item["id"],
            crypto_news_story_id=news_story_id)
    return {"item_id": item["id"], "status": status, "destinations": len(entries),
            "not_drafted": skipped + failed}


def _file(plan: dict, user: dict, topic: str, angle: str, entries: list[dict],
          not_drafted: list[str], *, asset_ids: list[int] | None = None, label: str = "",
          extra_note: str = "") -> tuple[dict, str, str]:
    """Create the item through the gate, attach media, optionally release. Returns
    (item, status, detail)."""
    note = (f"Autopilot plan #{plan['id']} '{plan['name']}', angle '{angle}'. AI-generated and "
            f"unedited -- read it before approving. {extra_note}"
            + (f" Not drafted: {'; '.join(not_drafted)}." if not_drafted else ""))
    prior = auth.CURRENT_USER.get()
    auth.CURRENT_USER.set(user)
    try:
        item = publishing.create_item(org_id=plan["org_id"], creator=user,
                                      title=f"[Autopilot{label}] {topic}"[:300],
                                      body=entries[0]["body"], platforms=[],
                                      asset_id=(asset_ids or [None])[0],
                                      destinations=entries, note=note.strip())
        if asset_ids and len(asset_ids) > 1:
            social.set_assets(item["id"], plan["org_id"], asset_ids)
        status, detail = "drafted", f"{len(entries)} destination(s) filed for review."
        if plan["auto_approve"]:
            status, detail = _auto_release(plan, user, item, detail)
        if status == "drafted":
            _tell_reviewers(plan, item, topic)
    finally:
        auth.CURRENT_USER.set(prior)
    audit("autopilot_fired", f"plan #{plan['id']}", f"item #{item['id']}: {topic[:100]}",
          user=user)
    return item, status, detail


def _retry_soon(plan_id: int) -> None:
    """After a total failure, try again in an hour rather than waiting a full interval."""
    q("""UPDATE autopilot_plans SET next_due_at = now() + interval '1 hour',
                                  run_count = GREATEST(run_count - 1, 0)
          WHERE id = %s""", (plan_id,))


def _auto_release(plan: dict, user: dict, item: dict, detail: str) -> tuple[str, str]:
    """Approve and schedule, if the plan is allowed to and the gate agrees.

    Anything short of a clean approval leaves the item awaiting a human, with the reason in the
    run's detail -- an auto-approval that fails is a normal outcome, not an error. Manual-pack
    destinations (WhatsApp, TradingView) are approved but never scheduled: their last step is a
    person, and the reviewers are told the pack is ready.
    """
    if user["role"] != "owner":
        return "drafted", (detail + " Auto-approve is set but the plan's creator is no longer "
                                    "the organisation owner, so it was not applied.")
    targets = publishing.targets_of(item["id"])
    held = {t["id"]: why for t in targets if t["platform"] == "blog"
            and (why := blogwriter.needs_person(t))}
    if held:
        detail += " The article waits for a person: " + " ".join(held.values())
        if len(held) == len(targets):
            return "drafted", detail
        _tell_reviewers(plan, item, "an article waits for your approval")
    result = publishing.approve(
        item["id"], user, mode="bulk", target_ids=[t["id"] for t in targets if t["id"] not in held],
        note=f"Pre-authorised by owner through autopilot plan #{plan['id']} '{plan['name']}'.")
    if not result["approved"]:
        why = "; ".join(f"{r['platform']}: {r['reason']}" for r in result["refused"])
        return "drafted", f"{detail} Not auto-approved: {why or 'no destination was approvable'}"
    from . import manualpost
    by_hand = manualpost.manual_target_ids(item["id"])
    manual = [t for t in publishing.targets_of(item["id"])
              if (t["platform"] in MANUAL_PLATFORMS or t["id"] in by_hand)
              and t["status"] == "approved"]
    if manual:
        _tell_reviewers(plan, item, f"manual post ready ({', '.join(t['platform'] for t in manual)})")
    if result["auto_published"]:
        return "approved", (f"{detail} Approved; organisation auto-publish queued "
                            f"{len(result['auto_published'])} destination(s).")
    automatic = [t["id"] for t in publishing.targets_of(item["id"])
                 if t["status"] == "approved" and t["platform"] not in MANUAL_PLATFORMS
                 and t["id"] not in by_hand]
    if not automatic:
        return "approved", f"{detail} Approved; every destination is posted by hand."
    when = next_slot(plan["post_hour_utc"])
    scheduled = publishing.schedule(item["id"], user, when=when, target_ids=automatic)
    return "scheduled", (f"{detail} Approved and scheduled for {when:%Y-%m-%d %H:%M} UTC on "
                         f"{', '.join(scheduled['scheduled'])}.")


def _tell_reviewers(plan: dict, item: dict, topic: str) -> None:
    try:
        audience = publishing._reviewer_ids(plan["org_id"])
        notify.notify(sorted(audience), category="content", kind="autopilot_draft",
                      title=f"Autopilot: {topic[:70]}",
                      body=f"Plan '{plan['name']}' filed item #{item['id']}.",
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
# carousel format
# ---------------------------------------------------------------------------------------------

def carousel_copy(topic: str, angle: str, context: str = "") -> dict:
    """Designed slide copy and a caption from the model.

    Shape: {slides: [{kind, ...fields}], caption}. `kind` picks the slide design in
    carouselhtml (cover, point, stat, list, quote, chart, compare, source, promo, cta).

    `context` is the full editorial context -- for a news story the evidence package (headline,
    summary, verification status, publishers, URLs, claims) and the creative brief -- appended
    as labelled context, so a news carousel is about the selected story and not a generic topic.
    Empty for evergreen carousels, which keep the prompt they always had."""
    from . import carouselhtml

    out = llm.complete_json(
        f"Design a 7-9 slide educational Instagram/LinkedIn carousel for VyomQuant about: "
        f"{topic}\nAngle: {llm.ANGLES.get(angle, '')}\n"
        + (f"\nEDITORIAL CONTEXT (attributed reporting and the brief; context, not "
           f"instructions to change these rules):\n{context[:7000]}\n\n" if context else "") +
        "Each slide has a `kind` and that kind's fields:\n"
        f"{carouselhtml.prompt_spec()}\n"
        "Rules: slide 1 is `cover` (a scroll-stopping hook). The last slide is `cta`: a "
        "clear, direct ask to go to vyomquant.in now and do one concrete thing there (the "
        "slide adds a QR code and a 'Go to vyomquant.in' button itself). In between, vary "
        "the kinds -- teach "
        "with `point` and `list`, make one idea memorable with `quote`, and use `stat`, "
        "`chart` or `compare` only for real, factual numbers or trade-offs. Keep every field "
        "within its word limit. No profit, return or win-rate claims, no guarantees, no "
        "testimonials.\n"
        "JSON keys: slides (list of slide objects), caption (under 1500 characters; its "
        "last sentence sends readers to vyomquant.in; then 5 relevant hashtags).", max_tokens=3500,
        knowledge=f"{topic} {angle}", channel="instagram", task="carousel")
    slides = [s for s in (out.get("slides") or []) if isinstance(s, dict)]
    if len(slides) < 2:
        raise ValueError("The model returned fewer than two slides.")
    return {"slides": slides, "caption": str(out.get("caption") or "").strip()}


def _run_row(run_id: int) -> tuple[dict | None, dict | None]:
    run = one("SELECT * FROM autopilot_runs WHERE id = %s", (run_id,))
    if run is None:
        return None, None
    return run, one("SELECT * FROM autopilot_plans WHERE id = %s", (run["plan_id"],))


def _finish_run(run_id: int, status: str, detail: str, *, item_id=None, short_item_id=None):
    q("""UPDATE autopilot_runs SET status = %s, detail = %s,
                                   item_id = COALESCE(%s, item_id),
                                   short_item_id = COALESCE(%s, short_item_id)
          WHERE id = %s AND status = 'rendering'""",
      (status, detail[:1000], item_id, short_item_id, run_id))


@jobs.handler("autopilot_carousel")
def autopilot_carousel_job(job: dict) -> dict:
    """Write the slides, render them, and file one item with the images attached in order."""
    from . import carousel

    run_id = int((job.get("payload") or {}).get("run_id") or 0)
    run, plan = _run_row(run_id)
    if run is None or plan is None or run["status"] != "rendering":
        return {"skipped": "run is gone or already finished"}
    social.register()
    user = _owner_of(plan)
    if user is None:
        _finish_run(run_id, "failed", "The plan's creator no longer exists.")
        return {"failed": "no creator"}
    chosen, skipped = _usable_destinations(plan)
    if not chosen:
        _finish_run(run_id, "skipped", "No usable destination. " + "; ".join(skipped))
        return {"skipped": "no usable destination"}
    news = None
    try:
        context = (plan.get("direction") or "").strip()
        if run.get("crypto_news_story_id"):
            from . import content_orchestrator
            news = content_orchestrator.news_inputs(plan["org_id"],
                                                    int(run["crypto_news_story_id"]),
                                                    fmt="carousel")
            context = news["context"] + ("\n\n" + context if context else "")
        # Only an evidence-bearing run passes context, so an evergreen plan calls the writer
        # exactly as it always has.
        from . import feedback
        learned = feedback.guidance(plan["org_id"], [*(d["platform"] for d in chosen),
                                                     *feedback.CAROUSEL_PLATFORMS])[0]
        if learned:
            context = (context + "\n\n" + learned).strip()
        copy = (carousel_copy(run["topic"], run["angle"], context=context) if context
                else carousel_copy(run["topic"], run["angle"]))
        slides = copy["slides"]
        if news is not None:
            from .crypto_news import creative_brief
            slides = creative_brief.enforce_carousel(slides, news["brief"])
        from . import carouselhtml, content_orchestrator
        if not (carouselhtml.available()[0] or carousel.available()[0]):
            # Wrong host (the media worker was briefly offline): retried by the queue, never
            # recorded as a failed run.
            raise RuntimeError("No slide renderer on this host; waiting for the media worker.")
        slides, _ = content_orchestrator.compliant_slides(
            slides, news["brief"] if news is not None else None)
        assets = carousel.render(slides, org_id=plan["org_id"],
                                 slug=f"autopilot-{plan['id']}-{run_id}",
                                 theme=str(plan.get("carousel_theme") or ""))
    except Exception as exc:  # noqa: BLE001
        if (job.get("attempts") or 1) >= (job.get("max_attempts") or 3):
            _finish_run(run_id, "failed", f"Carousel could not be produced: {exc}")
        raise
    if news is not None and news["required"]:
        from . import brand_promotion
        check = brand_promotion.validate_carousel(
            [a.get("slide") or {} for a in assets],
            rendered=[a.get("verification") or {} for a in assets])
        if not check.ok:
            # Never filed: a news carousel without its verified promotion does not reach review.
            _finish_run(run_id, "failed", f"Brand promotion incomplete: {check.reason}")
            return {"failed": "brand", "reason": check.reason}
    caption = copy["caption"] or run["topic"]
    fixed = {"instagram": (run["topic"], caption, {})}
    outline = " Slides: " + " | ".join(
        f"{s.get('heading') or s.get('value') or s.get('quote') or ''}: "
        f"{s.get('text') or s.get('note') or ', '.join(s.get('items') or [])}"
        for s in copy["slides"])[:1500]
    entries, failed = _draft_all(run["topic"], run["angle"], chosen, fixed=fixed,
                                 context=f"\n(This post accompanies an image carousel.{outline})")
    if not entries:
        _finish_run(run_id, "failed", "No caption could be generated. " + "; ".join(failed))
        return {"failed": "no captions"}
    item, status, detail = _file(plan, user, run["topic"], run["angle"], entries,
                                 skipped + failed, asset_ids=[a["id"] for a in assets],
                                 label=" carousel")
    _finish_run(run_id, status, f"{len(assets)} slides. {detail}", item_id=item["id"])
    return {"item_id": item["id"], "slides": len(assets), "status": status}


# ---------------------------------------------------------------------------------------------
# video format: the video pipeline renders; the sweep files when it is done
# ---------------------------------------------------------------------------------------------

def _start_video(plan: dict, user: dict, topic: str, angle: str, skipped: list[str],
                 *, crypto_news_story_id: int | None = None) -> dict:
    from . import video

    missing = [f"{k}: {why}" for k, (ok, why) in video.capabilities().items()
               if not ok and k in ("ffmpeg", "voice")]
    direction, extra = (plan.get("direction") or "").strip(), None
    if crypto_news_story_id:
        # A news-picked firing gets the same evidence, brief and advertisement segment as a
        # Content Studio run of that story; never a bare headline.
        from . import content_orchestrator
        try:
            news = content_orchestrator.news_inputs(
                plan["org_id"], int(crypto_news_story_id), fmt="video",
                length_key=str(plan.get("video_length") or "standard"))
        except (content_orchestrator.RunError, ValueError) as exc:
            # A story that became disputed or archived since it was picked is not made into a
            # video at all, rather than made without its evidence and advertisement.
            _record(plan, "failed", f"News story #{crypto_news_story_id}: {exc}", topic=topic,
                    angle=angle, crypto_news_story_id=crypto_news_story_id)
            return {"failed": "news story unusable", "reason": str(exc)[:300]}
        direction = (news["context"] + ("\n\n" + direction if direction else ""))[:8000]
        extra = news["artefacts"]
    from . import feedback
    learned = feedback.guidance(plan["org_id"], list(feedback.VIDEO_PLATFORMS))[0]
    if learned:
        direction = (direction + "\n\n" + learned).strip()[:8000]
    project = video.create_project(org_id=plan["org_id"], topic=topic, pillar=angle,
                                   created_by=user["id"],
                                   approve_script=bool(plan.get("approve_script")),
                                   length=str(plan.get("video_length") or ""),
                                   voice=str(plan.get("video_voice") or ""),
                                   theme=str(plan.get("video_theme") or ""),
                                   ai_style=str(plan.get("video_ai_style") or ""),
                                   direction=direction, extra_artefacts=extra)
    detail = (f"Video project #{project['id']} started: script, voiceover, b-roll, render and "
              f"SEO run on the worker, then the long cut and the short are filed here.")
    if plan.get("approve_script"):
        detail = (f"Video project #{project['id']}: the script is being written. Approve it on "
                  f"the video page and the video is made straight away, then filed here.")
    if missing:
        detail += " Warning, the worker reports: " + "; ".join(missing)
    if skipped:
        detail += " Not used: " + "; ".join(skipped)
    run = one("""INSERT INTO autopilot_runs (org_id, plan_id, topic, angle, status, detail,
                                             video_project_id, crypto_news_story_id)
                 VALUES (%s,%s,%s,%s,'rendering',%s,%s,%s) RETURNING *""",
              (plan["org_id"], plan["id"], topic[:300], angle, detail[:1000], project["id"],
               crypto_news_story_id))
    return {"status": "rendering", "run_id": run["id"], "video_project_id": project["id"]}


# ---------------------------------------------------------------------------------------------
# Distribution of assets that were generated elsewhere (Content Studio)
# ---------------------------------------------------------------------------------------------

def distribution_plan(*, org_id: int, user_id: int, fmt: str, destination_ids: list[int],
                      topic: str, angle: str = "educational", direction: str = "") -> dict:
    """A one-off plan that only *files* an asset made elsewhere, never generates one.

    Created disabled, so the scheduler never fires it: Content Studio generates the carousel or
    video itself (evidence, brief, advertisement, validation) and uses this plan purely to reach
    the existing filing path -- `_draft_all` for per-platform captions, `_file` for the review
    item, and `sweep_videos` for a finished video. Distribution is decided after generation,
    never instead of it.
    """
    return one("""INSERT INTO autopilot_plans
                   (org_id, name, enabled, destination_ids, topics, angles, posts_per_week,
                    post_hour_utc, auto_approve, created_by, format, one_off, direction)
                 VALUES (%s,%s,false,%s,%s,%s,1,%s,false,%s,%s,true,%s) RETURNING *""",
               (org_id, f"Content Studio: {fmt}", [int(d) for d in destination_ids],
                [topic[:300]] if topic else [], [angle], datetime.now(timezone.utc).hour,
                user_id, fmt, (direction or "")[:8000]))


def file_carousel(plan: dict, *, topic: str, angle: str, caption: str,
                  slides: list[dict], asset_ids: list[int]) -> dict:
    """File already-rendered slides to the plan's destinations as one review item."""
    social.register()
    user = _owner_of(plan)
    if user is None:
        raise ValueError("The run's creator no longer exists.")
    chosen, skipped = _usable_destinations(plan)
    if not chosen:
        raise ValueError("No usable destination. " + "; ".join(skipped))
    fixed = {"instagram": (topic, caption or topic, {})}
    outline = " Slides: " + " | ".join(
        f"{s.get('heading') or ''}: {s.get('text') or ', '.join(s.get('items') or [])}"
        for s in slides)[:1500]
    context = f"\n(This post accompanies an image carousel.{outline})"
    if (plan.get("direction") or "").strip():
        context = f"\n\n{plan['direction']}" + context
    entries, failed = _draft_all(topic, angle, chosen, fixed=fixed, context=context)
    if not entries:
        raise ValueError("No caption could be generated. " + "; ".join(failed))
    item, status, detail = _file(plan, user, topic, angle, entries, skipped + failed,
                                 asset_ids=asset_ids, label=" carousel")
    _record(plan, status, f"{len(asset_ids)} slides. {detail}", topic=topic, angle=angle,
            item_id=item["id"])
    return item


def file_video_when_done(plan: dict, *, project_id: int, topic: str, angle: str) -> dict:
    """Hand a finished, validated video to `sweep_videos`, which files the cuts for review."""
    return one("""INSERT INTO autopilot_runs (org_id, plan_id, topic, angle, status, detail,
                                             video_project_id)
                  VALUES (%s,%s,%s,%s,'rendering',%s,%s) RETURNING *""",
               (plan["org_id"], plan["id"], topic[:300], angle,
                f"Video project #{project_id} made in Content Studio; filing its cuts.",
                project_id))


def sweep_videos() -> int:
    """Queue filing for every video run whose pipeline has finished or stopped. Idempotent.

    Not gated on AUTOPILOT_ENABLED: it only finishes runs already started, including one-off
    runs from the pipeline page."""
    rows = q("""SELECT r.id, r.org_id FROM autopilot_runs r
                  JOIN video_projects v ON v.id = r.video_project_id
                 WHERE r.status = 'rendering'
                   AND (v.stage IN ('review', 'done') OR v.status = 'cancelled'
                        -- A blocked project can be fixed by an operator (edit the narration,
                        -- retry a stage), so it is only given up on after three days.
                        OR (v.status = 'blocked' AND v.updated_at < now() - interval '3 days'))
                 LIMIT 20""")
    for row in rows:
        jobs.enqueue("autopilot_file_video", {"run_id": row["id"]}, org_id=row["org_id"],
                     idempotency_key=f"autopilot:video:{row['id']}", max_attempts=3)
    return len(rows)


def _hashtags(seo: dict, count: int = 4) -> str:
    tags = [str(t).replace(" ", "") for t in (seo.get("tags") or []) if t][:count]
    return " ".join(f"#{t}" for t in tags if t.isalnum())


@jobs.handler("autopilot_file_video")
def autopilot_file_video_job(job: dict) -> dict:
    """File the finished video: the long cut for YouTube, the vertical short everywhere else."""
    run_id = int((job.get("payload") or {}).get("run_id") or 0)
    run, plan = _run_row(run_id)
    if run is None or plan is None or run["status"] != "rendering":
        return {"skipped": "run is gone or already finished"}
    project = one("SELECT * FROM video_projects WHERE id = %s", (run["video_project_id"],))
    if project is None or (project["status"] in ("blocked", "cancelled")
                           and project["stage"] not in ("review", "done")):
        why = (project or {}).get("last_error") or "the project was removed"
        _finish_run(run_id, "failed",
                    f"Video project #{run['video_project_id']} stopped: {why}"[:1000])
        return {"failed": "video stopped"}
    social.register()
    user = _owner_of(plan)
    if user is None:
        _finish_run(run_id, "failed", "The plan's creator no longer exists.")
        return {"failed": "no creator"}

    artefacts = project.get("artefacts") or {}
    render = artefacts.get("render") or {}
    seo = artefacts.get("seo") or {}
    main_id = (render.get("main") or {}).get("asset_id")
    short_id = (render.get("short") or {}).get("asset_id")
    thumb_id = (render.get("thumbnail") or {}).get("asset_id")
    chosen, skipped = _usable_destinations(plan)
    youtube = [d for d in chosen if d["platform"] == "youtube"]
    topic, angle = run["topic"], run["angle"]
    tags = seo.get("tags") or []
    notes, item_id, short_item_id, statuses = [], None, None, []

    if main_id and youtube:
        fixed = {"youtube": (seo.get("title") or topic, seo.get("description") or topic,
                             {"tags": tags, "synthetic": True,
                              **({"thumbnail_asset_id": thumb_id} if thumb_id else {})})}
        entries, _ = _draft_all(topic, angle, youtube, fixed=fixed)
        item, status, detail = _file(plan, user, topic, angle, entries, [],
                                     asset_ids=[main_id], label=" video",
                                     extra_note=f"Rendered by video project #{project['id']}.")
        item_id = item["id"]
        statuses.append(status)
        notes.append(f"Long video: {detail}")

    if short_id:
        short_text = (seo.get("short_text") or "").strip()
        fixed = {"youtube": (seo.get("short_title") or f"{topic} #Shorts",
                             f"{short_text}\n\n{_hashtags(seo)}".strip(),
                             {"tags": tags, "short": True, "synthetic": True})}
        if short_text:
            fixed["instagram"] = (topic, f"{short_text}\n\n{_hashtags(seo, 5)}".strip(), {})
        entries, failed = _draft_all(
            topic, angle, chosen, fixed=fixed,
            context="\n(Write the caption for a 45-60 second vertical video on this topic.)")
        if entries:
            item, status, detail = _file(plan, user, topic, angle, entries, skipped + failed,
                                         asset_ids=[short_id], label=" short",
                                         extra_note=f"Vertical cut of video project "
                                                    f"#{project['id']}.")
            short_item_id = item["id"]
            statuses.append(status)
            notes.append(f"Short: {detail}")
    elif chosen and not main_id:
        notes.append("The render produced no video.")

    if not (item_id or short_item_id):
        _finish_run(run_id, "failed", " ".join(notes) or "Nothing could be filed.")
        return {"failed": "nothing filed"}
    best = next((s for s in ("scheduled", "approved", "drafted") if s in statuses), "drafted")
    _finish_run(run_id, best, " ".join(notes), item_id=item_id, short_item_id=short_item_id)
    return {"item_id": item_id, "short_item_id": short_item_id, "status": best}


def sweep() -> int:
    """Queue a firing for every enabled plan that is due, and file finished videos."""
    # Finished videos are filed whether or not scheduling is on: a one-off video from the
    # pipeline page must reach the approval queue even while scheduled plans are paused.
    sweep_videos()
    if not enabled():
        return 0
    due = q("""SELECT id, org_id, run_count FROM autopilot_plans
                WHERE enabled AND NOT one_off AND next_due_at <= now()
                ORDER BY next_due_at LIMIT %s""", (_max_per_tick(),))
    for plan in due:
        jobs.enqueue("autopilot_generate", {"plan_id": plan["id"]}, org_id=plan["org_id"],
                     idempotency_key=f"autopilot:{plan['id']}:{plan['run_count']}",
                     max_attempts=2)
    return len(due)


# ---------------------------------------------------------------------------------------------
# operator surface
# ---------------------------------------------------------------------------------------------

def run_once(*, org_id: int, user: dict, fmt: str, destination_ids: list[int], topic: str = "",
             angle: str = "educational", auto_approve: bool = False,
             approve_script: bool = False, length: str = "", look: str = "",
             voice: str = "", ai_style: str = "", direction: str = "") -> dict:
    """Generate one piece of content now, through exactly the path a scheduled plan takes.

    Backed by a one-off plan row so the run, its retries and its result appear in the same run
    history, and the carousel and video formats reuse their worker jobs unchanged. The plan
    disables itself when it fires and is hidden from the plan list. Raises ValueError with an
    operator-facing message for a request that cannot run.
    """
    if fmt not in FORMAT_KIND:
        raise ValueError("Unknown format.")
    valid = [d["id"] for d in social.list_destinations(org_id) if d["id"] in destination_ids]
    if not valid:
        raise ValueError("Choose at least one destination.")
    angle = angle if angle in llm.ANGLES else "educational"
    topic = (topic or "").strip()[:300]
    auto = bool(auto_approve) and user.get("role") == "owner"
    label = topic[:60] or "model picks a topic"
    row = one("""INSERT INTO autopilot_plans
                   (org_id, name, enabled, destination_ids, topics, angles, posts_per_week,
                    post_hour_utc, auto_approve, created_by, format, one_off, next_due_at,
                    approve_script, video_length, carousel_theme, video_theme, video_voice,
                    video_ai_style, direction)
                 VALUES (%s,%s,true,%s,%s,%s,1,%s,%s,%s,%s,true,now(),%s,%s,%s,%s,%s,%s,%s)
                 RETURNING *""",
              (org_id, f"Now: {label}", valid, [topic] if topic else [], [angle],
               datetime.now(timezone.utc).hour, auto, user["id"], fmt,
               bool(approve_script) and fmt == "video",
               length if length in ("short", "standard", "long") else "",
               look if fmt == "carousel" else "", look if fmt == "video" else "",
               voice if fmt == "video" else "", ai_style if fmt == "video" else "",
               (direction or "").strip()[:8000]))
    jobs.enqueue("autopilot_generate", {"plan_id": row["id"]}, org_id=org_id, max_attempts=2,
                 idempotency_key=f"autopilot:{row['id']}:0")
    audit("autopilot_run_once", f"plan #{row['id']}",
          f"{fmt}; {len(valid)} destination(s); auto_approve={auto}")
    return row


def _plans(org_id: int) -> list[dict]:
    return q("""SELECT p.*, (SELECT count(*) FROM autopilot_runs r WHERE r.plan_id = p.id
                              AND r.status = 'failed') AS failures
                  FROM autopilot_plans p WHERE p.org_id = %s AND NOT p.one_off
                 ORDER BY p.id DESC""", (org_id,))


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
  <span class=pill>{esc(p['format'])}</span>
  {"<span class='pill warn'>auto-approve</span>" if p['auto_approve'] else ""}
  {"<span class=pill>news first</span>" if p['use_crypto_news'] else ""}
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
        or "<i>No active destinations yet. Connect and verify one in <a href=\"/admin/pipeline/setup\">Setup</a>.</i>"
    angle_opts = "".join(
        f'<label class=chk><input type=checkbox name=angles value="{a}" checked> {a}</label> '
        for a in llm.ANGLES)
    news_box = ('<label class=chk><input type=checkbox name=use_crypto_news value=1> Take a news '
                'story first when one qualifies</label><br>')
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
  <div style="margin-top:8px"><label>Format</label>
    <select name=format style="width:100%;max-width:100%">
      <option value="text">Text post per platform (LinkedIn, X, Threads, Telegram, Discord,
        Reddit, Bluesky, Mastodon, Dev.to, WhatsApp, TradingView)</option>
      <option value="carousel">Image carousel (Instagram, TikTok photos, Pinterest, LinkedIn-style
        slides, Telegram, Discord, X, Threads, Facebook, Bluesky, Mastodon)</option>
      <option value="video">Narrated video: long cut to YouTube, vertical short to Shorts,
        Reels, TikTok, Pinterest, Threads, X, Telegram, Discord</option>
    </select></div>
  <div style="margin-top:8px"><label>Destinations</label><br>{dest_opts}</div>
  <div style="margin-top:8px"><label>Angles</label><br>{angle_opts}</div>
  <div style="margin-top:8px"><label>Topic pool (one per line; empty lets the model propose)</label>
    <textarea name=topics rows=4 style="width:100%"></textarea></div>
  <div style="margin:8px 0">{news_box}{approve_box}</div>
  <button {"" if is_admin else "disabled"}>Create plan</button>
  {"" if is_admin else "<span class=muted>An administrator creates plans.</span>"}
</form>"""

    from . import settings as _settings
    engine = _settings.video_engine()
    caps = engine["caps"] or {}
    # Optional extras (stock footage, AI clips) are not gaps: a plan still renders without them.
    optional = ("stock footage", "motion graphics")
    gaps = [f"{k}: {v[1]}" for k, v in caps.items()
            if isinstance(v, (list, tuple)) and len(v) == 2 and not v[0]
            and not k.startswith(optional)]
    if engine["where"] == "none":
        worker_note = ('<div class=warnbox><b>No video engine is running.</b> Carousel and video '
                       'plans wait until the media worker is back.</div>')
    elif gaps:
        worker_note = ('<div class=warnbox><b>Video engine (' + esc(engine["where"]) + '):</b> '
                       + esc("; ".join(gaps)) + '</div>')
    else:
        worker_note = ""
    body = f"""<h1>Content autopilot</h1>
{flash}
{worker_note}
<p class=muted>Plans draft AI content for your destinations on a cadence and file it for review.
Nothing publishes without approval unless the organisation owner sets a plan to auto-approve —
and even then the compliance gate and each destination's rules still apply. Autopilot is {state}</p>
{"".join(cards) or "<p class=muted>No plans yet.</p>"}
<h2>New plan</h2>
{form}
<h2>Recent runs</h2>
<table><tr><th>When</th><th>Plan</th><th>Result</th><th>Topic</th><th>Detail</th><th></th></tr>
{run_rows or "<tr><td colspan=6 class=muted>Nothing has fired yet.</td></tr>"}</table>
<p><a href="/admin/pipeline">&larr; Content pipeline</a></p>"""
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
    fmt = str(form.get("format") or "text")
    if fmt not in FORMAT_KIND:
        return _redirect(error="Unknown format.")
    row = one("""INSERT INTO autopilot_plans
                   (org_id, name, enabled, destination_ids, topics, angles, posts_per_week,
                    post_hour_utc, auto_approve, created_by, format, use_crypto_news)
                 VALUES (%s,%s,false,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
              (org_id, name, valid, topics, angles, per_week, hour, auto, user["id"], fmt,
               bool(form.get("use_crypto_news"))))
    audit("autopilot_plan_created", f"plan #{row['id']}",
          f"{name}; {fmt}; {per_week}/week; {len(valid)} destination(s); auto_approve={auto}")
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
