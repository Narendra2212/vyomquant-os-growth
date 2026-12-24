"""Centralised publishing: one reviewable item, every destination on one screen, one gate.

Requirement 4.7 asks for a single dashboard covering all connected accounts, with per-platform
previews, a metadata editor, individual *and* bulk approval, scheduling, and retry. This module
is that, and the thing to understand about it is that **the gate is the product**. Connectors can
arrive later; a review step that can be bypassed is worse than no review step, because it
produces the paperwork of approval without the fact of it.

Four rules are enforced here rather than trusted:

**Nothing publishes without an approval row.** `publish_target` reads the target's status and
refuses anything that is not `approved` or `scheduled`, and the only writer of those statuses is
`approve`, which writes a `social_approvals` row in the same transaction. There is no code path
from `draft` to `published`.

**The compliance gate runs before approval, not after.** `compliance.check()` over the shared
body, stored on the item, and a blocking finding makes approval impossible -- the same gate
`/approvals` and `/admin/studio` already apply to every outbound draft. `growth-os.md` is
unambiguous that it is never bypassed, and a publishing path that skipped it would be the one
hole in an otherwise complete fence.

**An internal draft is never presented as a platform draft.** `draft_kind` is a column, default
`internal`, and only a connector that actually created something on the platform may set it to
`native`. Requirement 4.6 forbids the misrepresentation; a default of `internal` means the
misrepresentation requires someone to write code to cause it.

**Auto-publish is off unless an administrator turned it on.** `organisations.auto_publish_enabled`
defaults to false. When it is false, approval moves a target to `approved` and a human schedules
or publishes it; there is no configuration of this module that makes content go out unreviewed.

The publication *rollup* -- published, partially published, failed -- is derived from the target
rows and never stored. Same judgement `tasks` makes about overdue, for the same reason: a stored
rollup needs a writer, and a writer that marks an item published while a target is still retrying
is lying about something a reviewer is about to act on.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import blog, compliance, jobs, media, notify
from .auth import ROLE_RANK, audit
from .common import require_admin, require_editor, require_viewer
from .db import one, q, tone, tq, tx
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["publishing"])
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")

#: The rank that may approve a destination. Publishing to the company's public channels is a
#: higher-stakes act than approving an outreach email, which `/approvals` gates at `editor`.
REVIEWER_ROLE = "manager"

#: Statuses from which a target may still be approved.
REVIEWABLE: frozenset[str] = frozenset({"draft", "awaiting_review", "changes_requested"})

#: Statuses that mean this destination is finished, one way or another.
TARGET_TERMINAL: frozenset[str] = frozenset({"published", "cancelled"})

#: Statuses from which publishing is permitted. The whole gate, in one place: anything outside
#: this set cannot reach a platform.
PUBLISHABLE: frozenset[str] = frozenset({"approved", "scheduled"})

STATUS_LABEL = {
    "processing": "Converting",
    "conversion_failed": "Cannot be prepared",
    "draft": "Draft ready",
    "awaiting_review": "Awaiting review",
    "changes_requested": "Changes requested",
    "approved": "Approved",
    "scheduled": "Scheduled",
    "publishing": "Publishing",
    "published": "Published",
    "failed": "Failed",
    # Distinct from "Failed" on purpose. Nothing is wrong with the platform; a rule is holding
    # this back and a person has to act. The wording says what to do rather than what happened.
    "blocked": "Blocked — needs a decision",
    "cancelled": "Cancelled",
}

#: Statuses an operator may return to `approved` for another attempt. `blocked` belongs here even
#: though a retry refuses again while the rule stands: confirming a destination, or granting a bot
#: posting rights, is exactly the action that clears it, and `pre_publish_block` runs before any
#: HTTP call -- so re-running it costs nothing and cannot publish twice.
RETRYABLE: frozenset[str] = frozenset({"failed", "blocked"})

ITEM_STATUS_LABEL = {
    "preparing": "Preparing",
    "awaiting_review": "Awaiting review",
    "changes_requested": "Changes requested",
    "approved": "Approved",
    "scheduled": "Scheduled",
    "publishing": "Publishing",
    "complete": "Complete",
    "cancelled": "Cancelled",
}


def is_reviewer(user) -> bool:
    return bool(user) and ROLE_RANK.get(user["role"], 0) >= ROLE_RANK[REVIEWER_ROLE]


# ---------------- policy ----------------

@dataclass(frozen=True, slots=True)
class Policy:
    auto_publish: bool
    second_reviewer: bool


def policy(org_id: int) -> Policy:
    row = one("""SELECT auto_publish_enabled, require_second_reviewer FROM organisations
                  WHERE id = %s""", (org_id,))
    if row is None:
        # No organisation resolved: assume the strictest policy rather than the loosest. A
        # missing row must never be the reason content went out unreviewed.
        return Policy(auto_publish=False, second_reviewer=True)
    return Policy(auto_publish=row["auto_publish_enabled"],
                  second_reviewer=row["require_second_reviewer"])


# ---------------- creating an item ----------------

def create_item(*, org_id: int, creator, title: str, body: str, platforms,
                asset_id: int | None = None, video_project_id: int | None = None,
                draft_id: int | None = None, note: str = "",
                destinations: list[dict] | None = None) -> dict:
    """Create a reviewable item with one target per destination.

    `note` lets the calling feature add provenance to the system approval row -- for example
    that a draft was assembled from a clipping provider's transcript and is unedited. It exists
    so a feature can say that *without* writing `social_approvals` itself: this module is the
    only writer of the approval trail, and a module that could insert a row there could insert
    one that says `approved`. `test_no_creative_module_writes_a_publishing_target` enforces
    that, and this parameter is how a caller contributes to the trail without crossing it.

    The note reaches reviewers and never the audience: it goes on the approval row, not into
    `body`, which is what publishes.

    The compliance gate runs here, at creation, so a blocking finding is visible before anyone
    spends time editing per-platform copy. It runs again at approval, because the body can be
    edited in between and a gate that only ran once is a gate on the first draft.

    Per-platform text starts as the shared body, trimmed to each platform's own limit from
    `media.PLATFORM_SPECS`. Trimming the *starting point* is not the same as truncating what gets
    published: the reviewer sees and edits the result, and `validate_target` refuses to approve
    anything still over the limit.

    `destinations` IS THE MULTI-DESTINATION PATH, AND WHY IT LIVES HERE.

    Passing it creates one target per *place* rather than one per platform, so a campaign going
    to three Telegram channels and two subreddits is five targets under one item -- one body, one
    compliance result, one approval trail. Each entry is a dict:

        {"destination_id": int, "platform": str, "title": str, "body": str, "options": dict}

    with `title`, `body` and `options` optional and falling back to the shared values.

    It is a parameter on this function rather than a new function in `social/` because this
    module is the only writer of `social_platform_targets` and `social_approvals`.
    `test_no_creative_module_writes_a_publishing_target` enforces that, and a composer that
    inserted its own targets could insert one that says `approved`. The composer therefore
    supplies content and this function decides what a target is.

    `platforms` is ignored when `destinations` is given, because the platform of a target is a
    property of the place it goes to and accepting both would allow them to disagree.
    """
    if not (title or "").strip():
        raise HTTPException(400, "Give this item a title so it can be found later.")

    if destinations:
        wanted = [d["platform"] for d in destinations]
        unknown = sorted({p for p in wanted if p not in media.PLATFORM_SPECS})
        if unknown:
            raise HTTPException(400, f"No platform limits are recorded for: {', '.join(unknown)}."
                                     f" A destination cannot be validated without them.")
        seen = {(d["destination_id"], d["platform"]) for d in destinations}
        if len(seen) != len(destinations):
            raise HTTPException(400, "The same destination was chosen twice.")
    else:
        wanted = [p for p in dict.fromkeys(platforms) if p in media.PLATFORM_SPECS]
    if not wanted:
        raise HTTPException(400, "Choose at least one destination.")

    # `channel='youtube'` and `kind='content'`: the gate's rules for a platform post, which is
    # what this is regardless of which platforms are selected. The ASCI disclaimer obligation
    # does not vary by network.
    checked = compliance.check(body or "", "youtube", "content")

    with tx() as c:
        item = tone(c, """INSERT INTO social_content_items (org_id, title, body, asset_id,
                                     video_project_id, draft_id, compliance, created_by, status)
                          VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'preparing') RETURNING *""",
                    (org_id, title.strip()[:300], checked.fixed_text or body or "", asset_id,
                     video_project_id, draft_id, json.dumps(checked.as_dict()), creator["id"]))
        for entry in (destinations or [{"platform": p} for p in wanted]):
            platform = entry["platform"]
            spec = media.PLATFORM_SPECS[platform]
            text = entry.get("body") or item["body"]
            if spec.text_limit and len(text) > spec.text_limit:
                text = text[:spec.text_limit]
            if destinations:
                # One row per place. The same ON CONFLICT expression applies: with a destination
                # supplied, COALESCE yields its id, so two different channels on one platform are
                # two permitted rows and the same channel twice is still refused.
                # `account_id` is resolved from the destination here rather than left null, and
                # that is a fix rather than a tidy-up: `_dispatch_publish` refuses a target whose
                # `account_id IS NULL` with "No <platform> account is connected", and this branch
                # never wrote one. So every destination-based target could be created, reviewed
                # and approved -- and then refused at the last step, on all four platforms. The
                # first real Telegram post hit exactly that.
                #
                # Resolved in the INSERT, not in Python, so it cannot drift from the destination
                # it belongs to, and scoped by org so a destination belonging to another
                # organisation cannot be borrowed by naming its id.
                tq(c, """INSERT INTO social_platform_targets
                           (org_id, item_id, platform, destination_id, account_id, status, title,
                            body, options, draft_kind)
                         VALUES (%s,%s,%s,%s,
                                 (SELECT social_account_id FROM social_destinations
                                   WHERE id = %s AND org_id = %s),
                                 'processing',%s,%s,%s,'internal')
                         ON CONFLICT (item_id, platform, COALESCE(destination_id, 0))
                           DO NOTHING""",
                   (org_id, item["id"], platform, entry["destination_id"],
                    entry["destination_id"], org_id,
                    (entry.get("title") or item["title"])[:300], text,
                    json.dumps(entry.get("options") or {})))
                continue
            # The conflict target names the expression, not just the two columns, because 023
            # replaced the plain UNIQUE (item_id, platform) with
            # UNIQUE (item_id, platform, COALESCE(destination_id, 0)) so that one item can reach
            # several channels on one platform. ON CONFLICT infers an index by matching its
            # definition, and a bare column list does not match an expression index -- which
            # surfaces as `InvalidColumnReference: there is no unique or exclusion constraint
            # matching the ON CONFLICT specification` rather than as a silent fallback.
            #
            # This insert leaves `destination_id` NULL, so COALESCE yields 0 and the guard still
            # means "one target per platform" for an item created this way. Items that fan out to
            # several destinations are built by the multi-destination path, which supplies a
            # destination per target.
            tq(c, """INSERT INTO social_platform_targets (org_id, item_id, platform, status,
                                                          title, body, draft_kind)
                     VALUES (%s,%s,%s,'processing',%s,%s,'internal')
                     ON CONFLICT (item_id, platform, COALESCE(destination_id, 0))
                       DO NOTHING""",
               (org_id, item["id"], platform, item["title"][:300], text))
        created = f"Item created for {len(wanted)} destination(s)."
        tq(c, """INSERT INTO social_approvals (org_id, item_id, decision, mode, actor_id, note)
                 VALUES (%s,%s,'submitted','system',%s,%s)""",
           (org_id, item["id"], creator["id"],
            f"{created} {note.strip()}".strip()[:1000]))

    audit("publish_item_created", f"item #{item['id']}",
          f"{title.strip()[:80]} -> {', '.join(wanted)}")
    attach_variants(item["id"], org_id)
    return get_item(item["id"], org_id)


def attach_variants(item_id: int, org_id: int) -> dict:
    """Point each target at the rendition it will publish, and advance it out of `processing`.

    Called after creation and again from the job tick, because conversion is asynchronous: a
    target cannot know its variant until the build finishes. A target whose rendition the planner
    ruled out becomes `conversion_failed` carrying the planner's own reason, which is why that
    status renders as an explanation rather than a red cross.
    """
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    if item["asset_id"] is None:
        # A text-only item -- from a studio draft, say -- has no media to wait for, so every
        # target is reviewable immediately.
        q("""UPDATE social_platform_targets SET status = 'draft', updated_at = now()
              WHERE item_id = %s AND status = 'processing'""", (item_id,))
        return {"item_id": item_id, "ready": 0, "text_only": True}

    ready, failed, waiting = 0, 0, 0
    for target in targets_of(item_id):
        if target["status"] != "processing":
            continue
        primary = one("""SELECT id, status, note FROM media_variants
                          WHERE asset_id = %s AND platform = %s AND purpose = 'primary'""",
                      (item["asset_id"], target["platform"]))
        thumb = one("""SELECT id FROM media_variants
                        WHERE asset_id = %s AND platform = %s
                          AND purpose IN ('thumbnail', 'cover') AND status = 'ready'""",
                    (item["asset_id"], target["platform"]))
        if primary is None:
            waiting += 1
            continue
        if primary["status"] == "ready":
            q("""UPDATE social_platform_targets
                    SET status = 'draft', variant_id = %s, thumbnail_variant_id = %s,
                        note = '', updated_at = now()
                  WHERE id = %s AND status = 'processing'""",
              (primary["id"], thumb["id"] if thumb else None, target["id"]))
            ready += 1
        elif primary["status"] in ("skipped", "failed"):
            q("""UPDATE social_platform_targets
                    SET status = 'conversion_failed', note = %s, updated_at = now()
                  WHERE id = %s AND status = 'processing'""",
              (primary["note"] or "The rendition this destination needs is not available.",
               target["id"]))
            failed += 1
        else:
            waiting += 1
    return {"item_id": item_id, "ready": ready, "conversion_failed": failed,
            "still_converting": waiting}


@jobs.handler("publish_attach_variants")
def attach_variants_job(job: dict) -> dict:
    """Re-check conversion progress for one item.

    Raising while renditions are still building means `jobs.fail` reschedules with backoff, so
    this waits and looks again rather than leaving targets stuck in `processing` forever with
    nothing scheduled to revisit them.
    """
    item_id = int(job["payload"]["item_id"])
    item = one("SELECT org_id FROM social_content_items WHERE id = %s", (item_id,))
    if item is None:
        return {"skipped": "item no longer exists"}
    result = attach_variants(item_id, item["org_id"])
    if result.get("still_converting"):
        raise RuntimeError(f"{result['still_converting']} rendition(s) are still converting.")
    return result


# ---------------- validation ----------------

@dataclass(frozen=True, slots=True)
class Problem:
    """One reason a target cannot be approved. `fixable` separates an editing problem from a
    structural one, so the UI can say "shorten this" rather than "contact an administrator"."""

    code: str
    message: str
    fixable: bool = True


def validate_target(item, target) -> list[Problem]:
    """Everything wrong with this destination, or an empty list.

    Returns all problems rather than the first, because a reviewer fixing one at a time through
    four round trips is the thing that makes people turn a review step off.
    """
    problems: list[Problem] = []
    spec = media.PLATFORM_SPECS.get(target["platform"])
    if spec is None:
        return [Problem("unknown_platform",
                        f"{target['platform']} is not a configured destination.", False)]

    blocking = (item["compliance"] or {}).get("blocking") or []
    if blocking:
        rules = ", ".join(f"{b['rule']} (\u201c{b['match']}\u201d)" for b in blocking)
        problems.append(Problem(
            "compliance",
            f"The compliance gate blocked this text: {rules}. Edit the shared text and "
            f"re-check; nothing can be approved while a blocking finding stands.", True))

    if target["status"] == "conversion_failed":
        problems.append(Problem("conversion", target["note"] or
                                "The rendition this destination needs is not available.", False))
    elif target["status"] == "processing":
        problems.append(Problem("processing",
                                "The rendition for this destination is still converting.", False))

    if not (target["body"] or "").strip():
        problems.append(Problem("empty", "This destination has no text."))
    if spec.text_limit and len(target["body"] or "") > spec.text_limit:
        over = len(target["body"]) - spec.text_limit
        problems.append(Problem(
            "too_long",
            f"{spec.label} accepts {spec.text_limit} characters and this is {over} over."))

    if target["platform"] == "blog":
        problems += [Problem("article", text) for text in blog.target_problems(target)]

    if item["asset_id"] is not None and target["variant_id"] is None \
            and target["status"] not in ("conversion_failed", "processing"):
        problems.append(Problem("no_media",
                                "No prepared media is attached to this destination.", False))
    return problems


def can_approve(item, target, user, *, prior_approver_ids=None) -> tuple[bool, str]:
    """Whether `user` may approve this destination, and why not when they may not."""
    if not is_reviewer(user):
        return False, (f"Your role ({user['role']}) cannot approve a publication. "
                       f"Ask a manager, an administrator or the owner.")
    if item["org_id"] != user.get("org_id"):
        return False, "No such item."

    # `conversion_failed` and `processing` are outside REVIEWABLE, but their *reason* is the
    # useful part -- the planner's own words about why this destination cannot take this source.
    # Checking the status first would replace that with a generic sentence, which is how a
    # reviewer ends up unable to tell "too long for Reels" from "somebody already decided this".
    problems = validate_target(item, target)
    structural = [p for p in problems if not p.fixable]
    if structural:
        return False, structural[0].message
    if target["status"] not in REVIEWABLE:
        return False, (f"This destination is not awaiting a decision: it is "
                       f"{STATUS_LABEL[target['status']].lower()}.")
    if problems:
        return False, problems[0].message

    if policy(item["org_id"]).second_reviewer and user["role"] != "owner":
        # The organisation has asked for a second pair of eyes. The person who prepared the item
        # is not that, and neither is somebody approving their own earlier submission.
        if item["created_by"] == user["id"]:
            return False, ("Your organisation requires a second reviewer, and you prepared this "
                           "item. Ask another manager, an administrator or the owner.")
    return True, ""


# ---------------- approval ----------------

def approve(item_id: int, user, *, target_ids=None, mode: str = "individual",
            note: str = "") -> dict:
    """Approve one destination, or every reviewable destination in one decision.

    `mode='bulk'` is requirement 4.7's second approval mode and is recorded as one decision with
    per-destination children, not as N indistinguishable rows: "one person approved everything
    after reviewing it once" is a different fact from "each was reviewed separately", and an
    audit that cannot tell them apart is not much of an audit.

    A destination that cannot be approved does not fail the whole call in bulk mode -- it is
    reported and skipped. Refusing the lot because one platform's caption is too long is how a
    reviewer ends up approving each one individually to find the offender.
    """
    org_id = require_org_of(user)
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    if mode not in ("individual", "bulk"):
        raise HTTPException(400, "Approval mode must be individual or bulk.")

    candidates = targets_of(item_id)
    if target_ids:
        wanted = {int(t) for t in target_ids}
        candidates = [t for t in candidates if t["id"] in wanted]
    elif mode == "individual":
        raise HTTPException(400, "Name the destination to approve, or use bulk approval.")
    if not candidates:
        raise HTTPException(400, "No destination selected.")

    approved, refused = [], []
    #: Target ids, not just platform names, because `_auto_publish` needs to name the rows it
    #: queues and the platform name is not unique within an item.
    approved_ids: list[int] = []
    with tx() as c:
        parent_id = None
        if mode == "bulk":
            parent = tone(c, """INSERT INTO social_approvals (org_id, item_id, decision, mode,
                                                              actor_id, note)
                                VALUES (%s,%s,'approved','bulk',%s,%s) RETURNING id""",
                          (org_id, item_id, user["id"], note.strip()[:1000]))
            parent_id = parent["id"]
        for target in candidates:
            ok, why = can_approve(item, target, user)
            if not ok:
                refused.append({"platform": target["platform"], "reason": why})
                continue
            # The guarded UPDATE is the concurrency gate: two reviewers approving the same
            # destination at once would both pass `can_approve`, and only one changes a row.
            moved = tone(c, """UPDATE social_platform_targets
                                  SET status = 'approved', note = '', updated_at = now()
                                WHERE id = %s AND status = ANY(%s) RETURNING id, platform""",
                         (target["id"], sorted(REVIEWABLE)))
            if moved is None:
                refused.append({"platform": target["platform"],
                                "reason": "Someone else decided this destination a moment ago."})
                continue
            tq(c, """INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode,
                                                   bulk_of, actor_id, note)
                     VALUES (%s,%s,%s,'approved',%s,%s,%s,%s)""",
               (org_id, item_id, target["id"], mode, parent_id, user["id"],
                note.strip()[:1000]))
            approved.append(target["platform"])
            approved_ids.append(moved["id"])

    audit("publish_approved", f"item #{item_id}",
          f"{mode}: {', '.join(approved) or 'none'}"
          + (f"; refused {len(refused)}" if refused else ""))
    _sync_item_status(item_id, org_id)
    if approved:
        _notify_item(item, user, kind="content_approved",
                     title=f"Approved: {item['title'][:70]}",
                     body=f"{user['name']} approved {', '.join(approved)}.")
    # Deliberately outside the transaction above. A job queued inside it would be visible to a
    # worker the instant it committed -- or, worse, be queued and then have its approval rolled
    # back -- and `publish_target` re-reads the target by id, so it must not start before the
    # status it checks is durable.
    auto = _auto_publish(org_id, item_id, approved_ids, user)
    return {"approved": approved, "refused": refused, "auto_published": auto}


def _auto_publish(org_id: int, item_id: int, target_ids: list[int], user) -> list[int]:
    """Queue publication for destinations just approved, if the organisation asked for that.

    THIS IS THE ONE FUNCTION IN THE MODULE THAT CAN PUT CONTENT IN PUBLIC WITH A SINGLE HUMAN
    ACTION, SO IT IS THE SMALLEST IT CAN BE.

    It does not decide anything. `approve` has already run `can_approve` -- role, organisation,
    compliance, per-platform limits, the second-reviewer policy -- and has already written a
    `social_approvals` row in the same transaction as the status change. Every target id reaching
    here is one an authorised reviewer just approved. This only removes the *second* human step,
    scheduling, which is exactly what the organisation ticked the box to remove.
    `publish_target` still re-checks `status = ANY(PUBLISHABLE)` in its claiming UPDATE, so the
    gate survives even if this function is wrong.

    Off unless `organisations.auto_publish_enabled` is true, which defaults false, is admin-only
    and is audited on change. Before this existed the flag changed nothing but a banner, and the
    policy page said "With it on, an approval also publishes" -- a promise the code did not keep.

    The idempotency key is `publish:<target_id>`, the same key `publish_due_job`, the publish-now
    route and the retry route all use, so a destination cannot be queued twice by two paths.
    """
    if not target_ids or not policy(org_id).auto_publish:
        return []
    queued: list[int] = []
    for target_id in target_ids:
        try:
            release_publish_key(target_id)
            jobs.enqueue("publish_target", {"target_id": target_id}, org_id=org_id,
                         idempotency_key=f"publish:{target_id}", max_attempts=4)
            queued.append(target_id)
        except Exception:  # noqa: BLE001
            # One destination failing to queue must not lose the others or undo the approval.
            # The approval is already durable; this is recoverable from the publish-now button.
            log.exception("auto-publish could not queue target %s", target_id)
    if queued:
        # Audited separately from `publish_approved`, because "approved" and "sent without a
        # second decision" are different facts and the second is the one a post-mortem needs.
        audit("publish_auto_queued", f"item #{item_id}",
              f"{len(queued)} destination(s) queued automatically by organisation policy; "
              f"approver {user['id']}")
    return queued


def release_publish_key(target_id: int) -> None:
    """Free `publish:<target_id>` from a finished job so this destination can be queued again.

    WHY THIS IS NEEDED AT ALL.

    `jobs.enqueue` returns the *existing* row on an idempotency conflict and queues nothing, and
    the row outlives its own completion. The key is therefore a permanent claim on a target
    unless something releases it, which is right while a publish is pending and wrong once it has
    finished.

    THE SEQUENCE THIS PREVENTS, WHICH IS NOT HYPOTHETICAL.

    `TARGET_TERMINAL` is `{published, cancelled}` -- `failed` is not in it. So a destination that
    failed can be sent back with `request_changes`, edited, and approved again. Without this
    release, that second approval enqueues nothing: the failed job still holds the key. The
    target then sits at `approved` for ever, because `sweep_due` only looks at `scheduled`. A
    silent stall, in exactly the flow an operator uses after a first publish goes wrong.

    ONLY FINISHED JOBS ARE RELEASED.

    `status IN ('done','failed','cancelled')` is the whole safety of this function. A `queued` or
    `running` job keeps its key, so a second request cannot produce a second publication of the
    same destination -- which is the duplicate protection the key exists for.
    """
    q("""UPDATE jobs SET idempotency_key = NULL
          WHERE idempotency_key = %s AND status IN ('done','failed','cancelled')""",
      (f"publish:{target_id}",))


def request_changes(item_id: int, user, *, target_ids=None, note: str) -> dict:
    """Send destinations back for editing, with a mandatory reason."""
    org_id = require_org_of(user)
    if not note.strip():
        raise HTTPException(400, "Say what needs to change. The author will read it.")
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot review a publication.")

    selected = targets_of(item_id)
    if target_ids:
        wanted = {int(t) for t in target_ids}
        selected = [t for t in selected if t["id"] in wanted]
    changed = []
    with tx() as c:
        for target in selected:
            if target["status"] in TARGET_TERMINAL or target["status"] == "publishing":
                continue  # already gone, or in flight; a reviewer cannot recall it from here
            moved = tone(c, """UPDATE social_platform_targets
                                  SET status = 'changes_requested', note = %s, updated_at = now()
                                WHERE id = %s AND NOT (status = ANY(%s)) RETURNING platform""",
                         (note.strip()[:1000], target["id"],
                          sorted(TARGET_TERMINAL | {"publishing"})))
            if moved is None:
                continue
            tq(c, """INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode,
                                                   actor_id, note)
                     VALUES (%s,%s,%s,'changes_requested','individual',%s,%s)""",
               (org_id, item_id, target["id"], user["id"], note.strip()[:1000]))
            changed.append(target["platform"])
    audit("publish_changes_requested", f"item #{item_id}", note.strip()[:200])
    _sync_item_status(item_id, org_id)
    _notify_item(item, user, kind="content_rejected",
                 title=f"Changes requested: {item['title'][:70]}",
                 body=f"{user['name']}: {note.strip()[:300]}")
    return {"changed": changed}


def schedule(item_id: int, user, *, when, target_ids=None) -> dict:
    """Schedule approved destinations. Only an approved destination can be scheduled.

    The ordering is the gate: `status = 'approved'` in the WHERE clause means scheduling cannot
    be used to skip review, however the form is posted.
    """
    org_id = require_org_of(user)
    if when is None:
        raise HTTPException(400, "Pick a date and time.")
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot schedule a publication.")

    scheduled = []
    with tx() as c:
        for target in targets_of(item_id):
            if target_ids and target["id"] not in {int(t) for t in target_ids}:
                continue
            moved = tone(c, """UPDATE social_platform_targets
                                  SET status = 'scheduled', scheduled_at = %s, updated_at = now()
                                WHERE id = %s AND status = 'approved' RETURNING platform""",
                         (when, target["id"]))
            if moved is None:
                continue
            tq(c, """INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode,
                                                   actor_id, note)
                     VALUES (%s,%s,%s,'scheduled','individual',%s,%s)""",
               (org_id, item_id, target["id"], user["id"], f"Scheduled for {when}."))
            scheduled.append(target["platform"])
        tq(c, """UPDATE social_content_items SET scheduled_at = %s, updated_at = now()
                  WHERE id = %s""", (when, item_id))
    audit("publish_scheduled", f"item #{item_id}", f"{', '.join(scheduled)} at {when}")
    _sync_item_status(item_id, org_id)
    return {"scheduled": scheduled}


def reschedule(target_id: int, user, *, when) -> dict:
    """Move one already-scheduled destination to a new time, leaving no job behind.

    WHY THIS IS NOT `schedule` WITH A NEW TIME.

    `schedule` moves a target from `approved` to `scheduled` and its WHERE clause says
    `status = 'approved'`, which is the gate that stops scheduling being used to skip review. A
    target that is already `scheduled` therefore does not move, so calling it again silently
    does nothing -- the calendar would appear to reschedule and change no time at all.

    THE DUPLICATE-JOB HAZARD THIS EXISTS TO CLOSE.

    `sweep_due` enqueues `publish_target` once `scheduled_at <= now()`. So a destination whose
    time has already passed may have a *queued* job waiting for the next tick. Moving its time
    later without touching that job publishes it at the old time anyway, which is the exact
    failure requirement 13 names: "never leave old duplicate jobs scheduled after a reschedule".

    So a queued job for this target is cancelled first, and only then is the key released and the
    time moved. Cancel-and-re-enqueue rather than mutating the job row in place, because both
    actions then appear on /admin/jobs and in the audit trail; a mutated row loses the fact that
    a publication was once imminent.

    A RUNNING JOB IS REFUSED RATHER THAN CANCELLED.

    `running` means a publish is in flight against the platform. Cancelling the row would not
    recall the request, and moving the time would invite a second publication of the same
    destination once the key was released. There is no safe reschedule of a publish that is
    already happening, so this says so instead of guessing.
    """
    org_id = require_org_of(user)
    if when is None:
        raise HTTPException(400, "Pick a date and time.")
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot reschedule a publication.")

    target = one("""SELECT t.*, i.title FROM social_platform_targets t
                      JOIN social_content_items i ON i.id = t.item_id
                     WHERE t.id = %s AND t.org_id = %s""", (target_id, org_id))
    if target is None:
        raise HTTPException(404, "That destination does not belong to this organisation.")
    if target["status"] not in PUBLISHABLE:
        raise HTTPException(
            400, f"{target['platform']} is {STATUS_LABEL[target['status']].lower()}, so there is "
                 f"nothing to reschedule. Only an approved or scheduled destination has a time.")

    running = one("""SELECT id FROM jobs
                      WHERE idempotency_key = %s AND status = 'running' LIMIT 1""",
                  (f"publish:{target_id}",))
    if running is not None:
        raise HTTPException(
            409, f"A publish to {target['platform']} is already running, so its time cannot be "
                 f"moved. Wait for it to finish; if it fails, the destination can be rescheduled "
                 f"then.")

    previous = target["scheduled_at"]
    cancelled = q("""UPDATE jobs SET status = 'cancelled', locked_at = NULL, locked_by = NULL,
                                     updated_at = now()
                      WHERE idempotency_key = %s AND status = 'queued'
                  RETURNING id""", (f"publish:{target_id}",))
    # Only after the old job is cancelled: releasing first would let a concurrent sweep enqueue a
    # second job while the first was still queued.
    release_publish_key(target_id)

    with tx() as c:
        tone(c, """UPDATE social_platform_targets
                      SET status = 'scheduled', scheduled_at = %s, updated_at = now()
                    WHERE id = %s AND status = ANY(%s) RETURNING id""",
             (when, target_id, sorted(PUBLISHABLE)))
        tq(c, """INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode,
                                               actor_id, note)
                 VALUES (%s,%s,%s,'scheduled','individual',%s,%s)""",
           (org_id, target["item_id"], target_id, user["id"],
            (f"Rescheduled from {previous} to {when}." if previous
             else f"Scheduled for {when}.")
            + (f" {len(cancelled)} queued job(s) cancelled." if cancelled else "")))

    audit("publish_rescheduled", f"target #{target_id}",
          f"{target['platform']} {previous} -> {when}")
    _sync_item_status(target["item_id"], org_id)
    return {"platform": target["platform"], "from": previous, "to": when,
            "jobs_cancelled": len(cancelled)}


def cancel(item_id: int, user, *, target_ids=None, note: str = "") -> dict:
    """Cancel destinations that have not published. A published post is not recalled from here.

    Cancelling a published destination would need the platform's delete API, which is a
    different and irreversible operation from "do not publish this". Conflating them behind one
    button is how a post gets deleted by someone who meant to stop a schedule.
    """
    org_id = require_org_of(user)
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot cancel a publication.")
    cancelled, already = [], []
    with tx() as c:
        for target in targets_of(item_id):
            if target_ids and target["id"] not in {int(t) for t in target_ids}:
                continue
            if target["status"] == "published":
                already.append(target["platform"])
                continue
            moved = tone(c, """UPDATE social_platform_targets
                                  SET status = 'cancelled', note = %s, updated_at = now()
                                WHERE id = %s AND status <> 'published' RETURNING platform""",
                         (note.strip()[:1000], target["id"]))
            if moved is None:
                continue
            tq(c, """INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode,
                                                   actor_id, note)
                     VALUES (%s,%s,%s,'cancelled','individual',%s,%s)""",
               (org_id, item_id, target["id"], user["id"], note.strip()[:1000]))
            cancelled.append(target["platform"])
    audit("publish_cancelled", f"item #{item_id}", ", ".join(cancelled))
    _sync_item_status(item_id, org_id)
    return {"cancelled": cancelled, "already_published": already}


def edit_target(target_id: int, user, *, title: str | None = None, body: str | None = None,
                tags=None, options: dict | None = None) -> dict:
    """Edit one destination's metadata.

    An edit to an approved destination returns it to `changes_requested`: the approval was of
    particular words, and silently keeping it after they changed would make the approval record
    false. A published destination cannot be edited here at all -- the text is on the platform,
    and changing our copy of it would make the dashboard disagree with reality.
    """
    org_id = require_org_of(user)
    target = one("""SELECT t.*, i.created_by, i.org_id AS item_org FROM social_platform_targets t
                      JOIN social_content_items i ON i.id = t.item_id
                     WHERE t.id = %s AND t.org_id = %s""", (target_id, org_id))
    if target is None:
        raise HTTPException(404, "No such destination.")
    if target["status"] in ("published", "publishing"):
        raise HTTPException(409, "This destination has already gone out, so its text cannot be "
                                 "edited here. Change it on the platform itself.")

    spec = media.PLATFORM_SPECS.get(target["platform"])
    if body is not None and spec and spec.text_limit and len(body) > spec.text_limit:
        raise HTTPException(400, f"{spec.label} accepts {spec.text_limit} characters and this "
                                 f"is {len(body) - spec.text_limit} over.")
    revoked = target["status"] == "approved"
    with tx() as c:
        tq(c, """UPDATE social_platform_targets
                    SET title = coalesce(%s, title), body = coalesce(%s, body),
                        tags = coalesce(%s, tags), options = coalesce(%s, options),
                        status = CASE WHEN status = 'approved' THEN 'changes_requested'
                                      ELSE status END,
                        updated_at = now()
                  WHERE id = %s""",
           (title.strip()[:300] if title is not None else None,
            body if body is not None else None,
            list(tags) if tags is not None else None,
            json.dumps(options) if options is not None else None,
            target_id))
        if revoked:
            tq(c, """INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode,
                                                   actor_id, note)
                     VALUES (%s,%s,%s,'changes_requested','system',%s,%s)""",
               (org_id, target["item_id"], target_id, user["id"],
                "Approval withdrawn automatically: the text was edited after approval."))
    audit("publish_target_edited", f"target #{target_id}",
          f"{target['platform']}" + (" (approval withdrawn)" if revoked else ""))
    _sync_item_status(target["item_id"], org_id)
    return {"target_id": target_id, "approval_withdrawn": revoked}


def retry(item_id: int, user, *, target_ids=None) -> int:
    """Retry failed destinations. Returns how many were queued.

    Returns each to `approved` rather than straight to `publishing`: the approval still stands, and
    re-entering the publishable set is what lets `publish_target`'s guarded claim do its job. The
    old idempotency key is cleared so a deliberate retry is not mistaken for a duplicate request.
    """
    org_id = require_org_of(user)
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot retry a publication.")
    if get_item(item_id, org_id) is None:
        raise HTTPException(404, "No such item.")
    wanted = {int(t) for t in target_ids or ()}
    retried = 0
    for target in targets_of(item_id):
        if wanted and target["id"] not in wanted:
            continue
        if target["status"] not in RETRYABLE:
            continue
        release_publish_key(target["id"])
        # The WHERE repeats the guard so a status that changed between the read above and this
        # write cannot be dragged back to `approved`. `= ANY` rather than `= 'failed'` because a
        # blocked destination is retryable too: the operator has usually just done the thing
        # that unblocks it, and the gate re-runs before any HTTP call.
        q("""UPDATE social_platform_targets SET status = 'approved', last_error = NULL,
                                                updated_at = now()
              WHERE id = %s AND status = ANY(%s)""", (target["id"], sorted(RETRYABLE)))
        q("""INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode, actor_id,
                                           note)
             VALUES (%s,%s,%s,'retried','individual',%s,'Returned to approved for another attempt.')""",
          (org_id, item_id, target["id"], user["id"]))
        jobs.enqueue("publish_target", {"target_id": target["id"]}, org_id=org_id,
                     idempotency_key=f"publish:{target['id']}", max_attempts=4)
        retried += 1
    _sync_item_status(item_id, org_id)
    audit("publish_retried", f"item #{item_id}", f"{retried} destination(s)")
    return retried


def recheck_compliance(item_id: int, user, *, body: str | None = None) -> dict:
    """Re-run the gate over the shared text, optionally replacing it first.

    The path a blocked item takes back to reviewable. Editing does not mark it compliant: the
    text goes through `compliance.check()` again, so an edit that removes one blocking phrase and
    introduces another is caught rather than trusted.
    """
    org_id = require_org_of(user)
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    text = item["body"] if body is None else body
    checked = compliance.check(text or "", "youtube", "content")
    q("""UPDATE social_content_items SET body = %s, compliance = %s, updated_at = now()
          WHERE id = %s AND org_id = %s""",
      (checked.fixed_text or text or "", json.dumps(checked.as_dict()), item_id, org_id))
    audit("publish_compliance_rechecked", f"item #{item_id}",
          "ok" if checked.ok else f"blocked: {checked.blocking}")
    return {"ok": checked.ok, "blocking": checked.as_dict().get("blocking", [])}


# ---------------- publishing ----------------

def publish_target(target_id: int, *, actor=None) -> dict:
    """Hand one approved destination to its connector.

    **This is the gate.** `status = ANY(PUBLISHABLE)` is in the WHERE clause of the claiming
    UPDATE, so a destination that was never approved cannot be published by any caller, any
    retry, or any direct call to this function. The claim moves it to `publishing` in the same
    statement, which is also the duplicate-publication guard: a second job for the same target
    finds no row in a publishable state and returns rather than posting again.

    No connector exists yet. That is reported as a refusal naming what is missing, not
    simulated: requirement 13 is explicit that a placeholder integration must not be described
    as complete, and a function that returned success here would make the dashboard claim a post
    that does not exist.
    """
    claimed = one("""UPDATE social_platform_targets
                        SET status = 'publishing', attempts = attempts + 1, updated_at = now()
                      WHERE id = %s AND status = ANY(%s)
                  RETURNING *""", (target_id, sorted(PUBLISHABLE)))
    if claimed is None:
        current = one("SELECT status, platform FROM social_platform_targets WHERE id = %s",
                      (target_id,))
        if current is None:
            return {"skipped": "destination no longer exists"}
        return {"refused": f"{current['platform']} is "
                           f"{STATUS_LABEL[current['status']].lower()}, not approved. Nothing "
                           f"publishes without an approval record."}

    try:
        result = _dispatch_publish(claimed)
    except Exception as exc:
        q("""UPDATE social_platform_targets SET status = 'failed', last_error = %s,
                                                updated_at = now()
              WHERE id = %s""", (f"{type(exc).__name__}: {exc}"[:1000], target_id))
        _record(claimed, "failed", f"{type(exc).__name__}: {exc}", actor)
        raise

    # Only the platform's own confirmation makes this published (requirement 4.9). A connector
    # that cannot confirm returns no post id, and the target goes to `failed` rather than being
    # optimistically marked published.
    if not result.get("external_post_id"):
        # A connector that refused on a *rule* rather than a fault says so, and lands in
        # `blocked` instead of `failed`. The difference is what an operator should do next:
        # `failed` invites a retry, and retrying an unconfirmed destination, a channel the bot
        # cannot post in, or a community's minimum gap between promotional posts reproduces the
        # same refusal indefinitely. `blocked` names a decision waiting on a person.
        state = "blocked" if result.get("blocked") else "failed"
        reason = result.get("error", "The platform did not confirm the post.")
        q("""UPDATE social_platform_targets SET status = %s, last_error = %s, updated_at = now()
              WHERE id = %s""", (state, reason[:1000], target_id))
        _record(claimed, state, result.get("error", "no confirmation"), actor)
        _sync_item_status(claimed["item_id"], claimed["org_id"])
        return {state: reason}

    q("""UPDATE social_platform_targets
            SET status = 'published', published_at = now(), external_post_id = %s,
                external_url = %s, draft_kind = %s, last_error = NULL, updated_at = now()
          WHERE id = %s""",
      (result["external_post_id"], result.get("external_url"),
       result.get("draft_kind", claimed["draft_kind"]), target_id))
    _record(claimed, "published", result.get("external_url", ""), actor)
    _sync_item_status(claimed["item_id"], claimed["org_id"])
    return {"published": claimed["platform"], "post_id": result["external_post_id"]}


#: platform -> callable(target) -> {"external_post_id": ..., "external_url": ...}. Empty:
#: no connector is implemented. Registered by a connector module when one exists, so the
#: dashboard's "not connected" state is read from the absence of a key rather than hard-coded.
CONNECTORS: dict[str, object] = {}


def _dispatch_publish(target) -> dict:
    """Route to the platform's connector, or refuse with what is missing.

    The refusal text is what the operator sees on the dashboard, so it names the platform, the
    credential and the setup step rather than saying "not implemented".
    """
    connector = CONNECTORS.get(target["platform"])
    if connector is None:
        spec = media.PLATFORM_SPECS.get(target["platform"])
        raise RuntimeError(
            f"No {spec.label if spec else target['platform']} connector is configured, so this "
            f"cannot be published yet. The content is approved and waiting. "
            + (spec.api_note if spec else ""))
    if target["account_id"] is None:
        raise RuntimeError(
            f"No {target['platform']} account is connected. Connect one before publishing; the "
            f"approval stands and this destination will publish once an account is linked.")
    return connector(target)  # type: ignore[operator]


@jobs.handler("publish_target")
def publish_target_job(job: dict) -> dict:
    return publish_target(int(job["payload"]["target_id"]))


def sweep_due() -> dict:
    """Queue a publish job for every destination whose schedule has arrived.

    Each gets its own job keyed on the target, so one platform's failure neither blocks nor
    retries another's -- requirement 4.8's "if one platform fails, successful publications must
    remain recorded".

    WHY THIS IS A PLAIN FUNCTION AND A SWEEP RATHER THAN ONLY A JOB.

    The handler below was written, registered and correct, and nothing ever enqueued it. A
    scheduled destination therefore sat at `scheduled` for ever: the sweep only ran if somebody
    queued it by hand. That is the whole reason scheduling looked implemented and was not.

    It is now called directly by `jobs.tick()` through `jobs._SWEEPS`, which is better than
    queueing a sweep job for two reasons. It is a tick faster -- `tick` runs sweeps before it
    claims, so a target that came due is queued *and* published in the same pass instead of
    waiting for the next one. And it adds no row to the queue on a tick with nothing to do,
    so "a tick ran exactly the jobs that were waiting" stays true.

    The query is one indexed read with a LIMIT, which is what makes it cheap enough to run on
    every tick.
    """
    due = q("""SELECT id, org_id FROM social_platform_targets
                WHERE status = 'scheduled' AND scheduled_at IS NOT NULL
                  AND scheduled_at <= now()
                ORDER BY scheduled_at LIMIT 100""")
    for target in due:
        # A destination that failed once can be edited, re-approved and scheduled again, and its
        # finished job still holds `publish:<id>`. Without this release the sweep would queue
        # nothing for it -- every tick, for ever, silently, because the status stays `scheduled`.
        # A job still queued or running keeps its key, so nothing is published twice.
        release_publish_key(target["id"])
        jobs.enqueue("publish_target", {"target_id": target["id"]}, org_id=target["org_id"],
                     idempotency_key=f"publish:{target['id']}", max_attempts=4)
    return {"queued": len(due)}


@jobs.handler("publish_due")
def publish_due_job(job: dict) -> dict:
    """The queued form of `sweep_due`.

    Kept registered now that the tick calls `sweep_due` directly, because it is the handle an
    operator has: a sweep can be forced from /admin/jobs without waiting for a tick, and any
    `publish_due` row already queued before this change still runs.
    """
    return sweep_due()


def _record(target, decision: str, note: str, actor) -> None:
    q("""INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode, actor_id, note)
         VALUES (%s,%s,%s,%s,%s,%s,%s)""",
      (target["org_id"], target["item_id"], target["id"], decision,
       "individual" if actor else "system", actor["id"] if actor else None, note[:1000]))


# ---------------- rollup and status ----------------

def rollup(item_id: int) -> dict:
    """The publication outcome, computed from the destination rows.

    Derived and never stored. `partially_published` in particular is a relationship between
    rows: some published, some not. A column holding it would need a writer on every target
    transition, and the first one anybody forgot would leave the dashboard claiming a complete
    publication that was not.
    """
    rows = q("SELECT status FROM social_platform_targets WHERE item_id = %s", (item_id,))
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["status"]] = counts.get(row["status"], 0) + 1
    published = counts.get("published", 0)
    # `blocked` is deliberately neither live nor failed. Not live, because nothing will happen on
    # its own and showing the campaign as still working would misrepresent a wait with no end.
    # Not failed, because the retry button is the one remedy that cannot help it.
    live = [s for s in counts if s not in ("published", "cancelled", "failed",
                                           "conversion_failed", "blocked")]
    failed = counts.get("failed", 0) + counts.get("conversion_failed", 0)
    blocked = counts.get("blocked", 0)

    if not rows:
        state = "no_destinations"
    elif published and (failed or live or blocked):
        state = "partially_published"
    elif published:
        state = "published"
    elif live:
        state = "in_progress"
    elif blocked and not failed:
        state = "blocked"
    elif failed:
        state = "failed"
    else:
        state = "cancelled"
    return {"state": state, "counts": counts, "published": published, "failed": failed,
            "blocked": blocked, "outstanding": sum(counts[s] for s in live)}


ROLLUP_LABEL = {
    "no_destinations": "No destinations",
    "in_progress": "In progress",
    "published": "Published everywhere",
    "partially_published": "Partially published",
    "failed": "Failed",
    "blocked": "Blocked — needs a decision",
    "cancelled": "Cancelled",
}


def _sync_item_status(item_id: int, org_id: int) -> None:
    """Move the item's workflow status to match its destinations.

    The item status is a convenience for listing and filtering; the destinations are the truth.
    Deriving it here, in one place called after every mutation, is what stops it drifting --
    which is the failure a stored rollup would have.
    """
    rows = q("SELECT status FROM social_platform_targets WHERE item_id = %s", (item_id,))
    if not rows:
        return
    states = {r["status"] for r in rows}
    # `blocked` counts as workflow-terminal beside `failed`, which it is not obviously: nothing
    # further will happen on its own. The workflow has done everything it can and what remains is
    # a decision outside it. Leaving it out sent an item whose destinations were published and
    # blocked all the way down this chain to `preparing`, which claimed a finished campaign had
    # not started. The publication outcome stays in `rollup()`, where `blocked` is reported as
    # such rather than hidden inside "complete".
    if states <= TARGET_TERMINAL | {"failed", "conversion_failed", "blocked"}:
        status = "cancelled" if states <= {"cancelled"} else "complete"
    elif "publishing" in states:
        status = "publishing"
    elif "scheduled" in states:
        status = "scheduled"
    elif "approved" in states:
        status = "approved"
    elif "changes_requested" in states:
        status = "changes_requested"
    elif states & {"draft", "awaiting_review"}:
        status = "awaiting_review"
    else:
        status = "preparing"
    q("""UPDATE social_content_items SET status = %s, updated_at = now()
          WHERE id = %s AND org_id = %s""", (status, item_id, org_id))


def _notify_item(item, actor, *, kind: str, title: str, body: str) -> None:
    audience = _reviewer_ids(item["org_id"]) | ({item["created_by"]} if item["created_by"]
                                                 else set())
    notify.notify(sorted(audience), category="content", kind=kind, title=title, body=body,
                  link=f"/admin/publishing/{item['id']}", entity_type="social_content_item",
                  entity_id=item["id"], org_id=item["org_id"],
                  exclude_user_id=actor["id"] if actor else None)


def _reviewer_ids(org_id: int) -> set[int]:
    return {r["id"] for r in q(
        "SELECT id FROM users WHERE org_id = %s AND active AND role = ANY(%s)",
        (org_id, [r for r, rank in ROLE_RANK.items()
                  if rank >= ROLE_RANK[REVIEWER_ROLE]]))}


def require_org_of(user) -> int:
    org_id = user.get("org_id") if user else None
    if org_id is None:
        raise HTTPException(403, "No organisation in scope. Sign in again.")
    return int(org_id)


# ---------------- reads ----------------

def get_item(item_id: int, org_id: int):
    return one("SELECT * FROM social_content_items WHERE id = %s AND org_id = %s",
               (item_id, org_id))


def targets_of(item_id: int) -> list[dict]:
    return q("SELECT * FROM social_platform_targets WHERE item_id = %s ORDER BY platform",
             (item_id,))


def approval_history(item_id: int) -> list[dict]:
    return q(f"""SELECT a.decision, a.mode, a.note, a.target_id, a.bulk_of,
                        t.platform,
                        to_char(a.at AT TIME ZONE '{TZ}', 'DD Mon YYYY HH24:MI') AS at,
                        coalesce(u.name, 'system') AS who
                   FROM social_approvals a
                   LEFT JOIN social_platform_targets t ON t.id = a.target_id
                   LEFT JOIN users u ON u.id = a.actor_id
                  WHERE a.item_id = %s ORDER BY a.at, a.id""", (item_id,))


def list_items(org_id: int, *, status: str = "", search: str = "", limit: int = 40,
               offset: int = 0) -> list[dict]:
    where = ["i.org_id = %s"]
    params: list = [org_id]
    if status in ITEM_STATUS_LABEL:
        where.append("i.status = %s")
        params.append(status)
    if search.strip():
        where.append(r"i.title ILIKE %s ESCAPE '\'")
        params.append("%" + media._like_escape(search.strip()[:100]) + "%")
    params += [max(1, min(int(limit), 200)), max(0, int(offset))]
    return q(f"""SELECT i.*,
                        to_char(i.created_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') AS at,
                        (SELECT count(*) FROM social_platform_targets t WHERE t.item_id = i.id)
                          AS destinations,
                        (SELECT count(*) FROM social_platform_targets t
                          WHERE t.item_id = i.id AND t.status = 'published') AS published
                   FROM social_content_items i WHERE {' AND '.join(where)}
                  ORDER BY i.created_at DESC, i.id DESC LIMIT %s OFFSET %s""", tuple(params))


def connected_accounts(org_id: int) -> dict[str, dict]:
    return {r["platform"]: r for r in q(
        """SELECT platform, display_name, status, external_id FROM social_accounts
            WHERE org_id = %s AND status = 'connected'""", (org_id,))}

# =============================================================================================
# Routes
# =============================================================================================
#
# `require_viewer` as the floor so anyone in the admin area can read the queue, with every
# decision gated by `is_reviewer` inside the functions above. The policy screen is `require_admin`
# because turning auto-publish on is the one setting that can cause an unreviewed publication.


def _parse_when(raw: str):
    """A `datetime-local` value as an aware datetime in the display timezone, or None.

    Same reasoning as tasks.py: a naive value in a TIMESTAMPTZ column is read as UTC, which
    would silently move every schedule by the configured offset.
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        return datetime.fromisoformat(raw).replace(tzinfo=ZoneInfo(TZ))
    except Exception:
        raise HTTPException(400, "That date and time could not be read. Use the date picker.")


@router.get("/admin/publishing", response_class=HTMLResponse)
def dashboard(user=Depends(require_viewer), status: str = "", search: str = "", page: int = 1,
              msg: str = "", error: str = ""):
    """The approval queue: every item, every destination, one screen."""
    org_id = require_org()
    page = max(1, int(page))
    rows = list_items(org_id, status=status, search=search, limit=40, offset=(page - 1) * 40)
    accounts = connected_accounts(org_id)
    pol = policy(org_id)

    missing = [s.label for key, s in media.PLATFORM_SPECS.items() if key not in accounts]
    account_note = ""
    if missing:
        account_note = (
            '<div class=warnbox><b>No account is connected for: '
            + esc(", ".join(missing)) + '.</b> Content can be prepared, reviewed and approved '
            'now; it publishes once an account is linked. Nothing is lost by approving first.'
            '</div>')
    policy_note = ""
    if pol.auto_publish:
        policy_note = ('<div class=warnbox><b>Automatic publishing is enabled</b> for this '
                       'organisation. Approved destinations go out without a second step. '
                       '<a href="/admin/publishing/policy">Review the policy</a>.</div>')

    body_rows = "".join(_item_row(i) for i in rows) or (
        '<tr><td colspan=5 class=muted>Nothing queued. Prepare an item from the '
        '<a href="/admin/media">media library</a>.</td></tr>')
    status_opts = "".join(
        f'<option value="{s}" {"selected" if s == status else ""}>{esc(l)}</option>'
        for s, l in ITEM_STATUS_LABEL.items())

    return admin_page("Publishing approvals", f"""
<h1>Publishing approvals</h1>
{_flash(msg, error)}{account_note}{policy_note}
<form class="card row" method=get style="align-items:flex-end">
  <div style="flex:1;min-width:180px"><label>Search title</label>
    <input name=search value="{esc(search)}"></div>
  <div><label>Stage</label><select name=status style="width:auto">
    <option value="">any</option>{status_opts}</select></div>
  <button class=ghost>Filter</button>
  {'<a class="btn ghost" href="/admin/publishing/policy">Publishing policy</a>'
   if is_reviewer(user) else ''}
</form>
<div class=card><table><tr><th>Item</th><th>Stage</th><th>Destinations</th><th>Outcome</th>
<th>Created</th></tr>{body_rows}</table></div>""",
                      "publishing", notify.unread_count(user["id"]))


def _item_row(item) -> str:
    roll = rollup(item["id"])
    cls = {"published": "ok", "partially_published": "warn", "failed": "bad",
           "blocked": "warn"}.get(roll["state"], "")
    failed = f', {roll["failed"]} failed' if roll["failed"] else ""
    failed += f', {roll["blocked"]} blocked' if roll.get("blocked") else ""
    return (f'<tr><td><a href="/admin/publishing/{item["id"]}">{esc(item["title"])}</a></td>'
            f'<td><span class=pill>{esc(ITEM_STATUS_LABEL[item["status"]])}</span></td>'
            f'<td class=muted>{item["destinations"]}</td>'
            f'<td><span class="pill {cls}">{esc(ROLLUP_LABEL[roll["state"]])}</span>'
            f'<div class=muted>{roll["published"]} published{esc(failed)}</div></td>'
            f'<td class=muted style="white-space:nowrap">{esc(item["at"])}</td></tr>')


@router.get("/admin/publishing/policy", response_class=HTMLResponse)
def policy_page(user=Depends(require_admin), msg: str = ""):
    """The one setting that can cause an unreviewed publication, on its own page, admin only."""
    org_id = require_org()
    pol = policy(org_id)
    return admin_page("Publishing policy", f"""<h1>Publishing policy</h1>
{_flash(msg, "")}
<p class=muted>These apply to the whole organisation. Both default to the cautious setting.</p>
<form method=post class=card>
  <label class=chk><input type=checkbox name=auto_publish value=1
    {"checked" if pol.auto_publish else ""}>Publish approved destinations automatically</label>
  <div class=muted style="margin:6px 0 14px">Off by default. With this off, approving a
    destination marks it ready and a person schedules or publishes it. With it on, an approval
    is the last human step.</div>
  <label class=chk><input type=checkbox name=second_reviewer value=1
    {"checked" if pol.second_reviewer else ""}>Require a second reviewer</label>
  <div class=muted style="margin:6px 0 14px">Off by default. With this on, whoever prepared an
    item cannot approve it. The owner is always exempt, so a one-person organisation is not
    locked out.</div>
  <button>Save policy</button>
</form>
<p><a href="/admin/publishing">&larr; Back to approvals</a></p>""", "publishing", 0)


@router.post("/admin/publishing/policy")
async def policy_save(request: Request, user=Depends(require_admin)):
    org_id = require_org()
    form = await request.form()
    auto = bool(form.get("auto_publish"))
    second = bool(form.get("second_reviewer"))
    before = policy(org_id)
    q("""UPDATE organisations SET auto_publish_enabled = %s, require_second_reviewer = %s
          WHERE id = %s""", (auto, second, org_id))
    # Audited with both values, because "who turned automatic publishing on and when" is the
    # first question after an unreviewed post goes out.
    audit("publishing_policy_changed", f"org #{org_id}",
          f"auto_publish {before.auto_publish} -> {auto}; "
          f"second_reviewer {before.second_reviewer} -> {second}")
    return RedirectResponse("/admin/publishing/policy?msg=Policy+saved.", status_code=303)


@router.get("/admin/publishing/{item_id}", response_class=HTMLResponse)
def item_detail(item_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    """One item: the shared text, every destination's copy and state, and the decisions."""
    org_id = require_org()
    item = get_item(item_id, org_id)
    if item is None:
        raise HTTPException(404, "No such item.")
    targets = targets_of(item_id)
    accounts = connected_accounts(org_id)
    roll = rollup(item_id)
    reviewer = is_reviewer(user)

    approvable = [t for t in targets if can_approve(item, t, user)[0]]
    bulk = ""
    if reviewer and approvable:
        bulk = f"""<form method=post action="/admin/publishing/{item_id}/approve" class=card>
  <input type=hidden name=mode value=bulk>
  <b>Approve all {len(approvable)} ready destination(s)</b>
  <div class=muted style="margin:6px 0">One decision over
    {esc(", ".join(media.PLATFORM_SPECS[t["platform"]].label for t in approvable))}, recorded as
    a bulk approval rather than as separate reviews.</div>
  <label>Note (optional)</label><input name=note>
  <button class=ok style="margin-top:10px">Approve all</button></form>"""

    return admin_page(item["title"][:40], f"""
<a href="/admin/publishing" class=muted>&larr; Publishing approvals</a>
<h1 style="margin:6px 0 4px">{esc(item["title"])}</h1>
<div class=muted>{esc(ITEM_STATUS_LABEL[item["status"]])} &middot;
  {esc(ROLLUP_LABEL[roll["state"]])} &middot; {len(targets)} destination(s)</div>
{_flash(msg, error)}
{_compliance_card(item, reviewer)}
{bulk}
<h2>Destinations</h2>
{"".join(_target_card(item, t, accounts, reviewer) for t in targets)
 or '<div class=card class=muted>No destinations.</div>'}
{_history_card(item_id)}""", "publishing", notify.unread_count(user["id"]))


def _compliance_card(item, reviewer: bool) -> str:
    comp = item["compliance"] or {}
    blocking = comp.get("blocking") or []
    warnings = [w for w in (comp.get("warnings") or [])
                if w.get("rule") not in ("asci_disclaimer_added", "unsubscribe_added")]
    state = '<span class="pill bad">blocked</span>' if blocking else \
        '<span class="pill ok">passed</span>'
    detail = ""
    if blocking:
        detail = ('<div class=badbox><b>Blocked by compliance:</b> '
                  + ", ".join(f'{esc(b["rule"])} (&ldquo;{esc(b["match"])}&rdquo;)'
                              for b in blocking)
                  + '. Nothing can be approved until this is resolved.</div>')
    elif warnings:
        detail = ('<div class=warnbox>'
                  + ", ".join(f'{esc(w["rule"])}: &ldquo;{esc(w["match"])}&rdquo;'
                              for w in warnings) + '</div>')
    editor = ""
    if reviewer:
        editor = f"""<details style="margin-top:10px">
  <summary class=muted style="cursor:pointer">Edit the shared text and re-check</summary>
  <form method=post action="/admin/publishing/{item["id"]}/recheck" style="margin-top:8px">
    <textarea name=body rows=8>{esc(item["body"])}</textarea>
    <button class=ghost style="margin-top:8px">Save and re-check compliance</button>
    <div class=muted style="margin-top:6px">Re-checking does not approve anything. The gate runs
      again over the new text, so an edit that fixes one finding and introduces another is
      caught.</div>
  </form></details>"""
    return (f'<div class=card><div class=row style="justify-content:space-between">'
            f'<b>Shared text</b>{state}</div>{detail}'
            f'<div style="white-space:pre-wrap;margin-top:8px">{esc(item["body"])}</div>'
            f'{editor}</div>')


def _target_card(item, target, accounts, reviewer: bool) -> str:
    spec = media.PLATFORM_SPECS.get(target["platform"])
    label = spec.label if spec else target["platform"]
    # `blocked` is warn, not bad. Red reads as "something broke"; this is "someone has to
    # decide", and the destination's `last_error` already carries which rule and what to do.
    cls = {"published": "ok", "approved": "ok", "failed": "bad", "cancelled": "bad",
           "conversion_failed": "bad", "awaiting_review": "warn", "draft": "warn",
           "changes_requested": "warn", "scheduled": "warn",
           "blocked": "warn"}.get(target["status"], "")

    # The internal-versus-native distinction, stated rather than implied (requirement 4.6).
    draft_note = (
        '<span class="pill ok">native platform draft</span>' if target["draft_kind"] == "native"
        else '<span class=pill>internal draft</span>')
    connected = target["platform"] in accounts
    account_line = (f'<div class=muted>Account: {esc(accounts[target["platform"]]["display_name"] or accounts[target["platform"]]["external_id"])}</div>'
                    if connected else
                    '<div class=muted>No account connected. Approval is still recorded; '
                    'publication waits for a connection.</div>')

    problems = validate_target(item, target)
    problem_html = ""
    if problems:
        problem_html = ('<div class="' + ("badbox" if any(not p.fixable for p in problems)
                                           else "warnbox") + '">'
                        + "<br>".join(esc(p.message) for p in problems) + '</div>')

    published_line = ""
    if target["status"] == "published":
        link = (f' <a href="{esc(target["external_url"])}" target=_blank rel=noopener>view post</a>'
                if target["external_url"] else "")
        published_line = (f'<div class=muted>Post id {esc(target["external_post_id"] or "")}'
                          f'{link}</div>')
    error_line = ""
    if target["last_error"]:
        error_line = (f'<div class=badbox style="margin-top:8px">{esc(target["last_error"])}</div>')

    limit_note = ""
    if spec and spec.text_limit:
        used = len(target["body"] or "")
        over = used > spec.text_limit
        limit_note = (f'<div class=muted>{used}/{spec.text_limit} characters'
                      f'{" — over the limit" if over else ""}</div>')

    is_article = target["platform"] == "blog"
    details = blog.details_html(target) if is_article else ""
    extra_fields = blog.editor_html(target) if is_article else ""
    tags = blog.tags_of(target) if is_article else target["tags"] or []
    editor = ""
    if reviewer and target["status"] not in ("published", "publishing"):
        editor = f"""<details style="margin-top:10px">
  <summary class=muted style="cursor:pointer">Edit this destination&rsquo;s text</summary>
  <form method=post action="/admin/publishing/target/{target["id"]}/edit" style="margin-top:8px">
    <label>Title</label><input name=title value="{esc(target["title"])}">
    <label style="display:block;margin-top:8px">Text for {esc(label)}</label>
    <textarea name=body rows={24 if is_article else 6}>{esc(target["body"])}</textarea>
    {extra_fields}
    <label style="display:block;margin-top:8px">Tags, comma separated</label>
    <input name=tags value="{esc(", ".join(tags))}">
    <button class=ghost style="margin-top:8px">Save</button>
    <div class=muted style="margin-top:6px">Editing an approved destination withdraws its
      approval: the approval was of particular words.</div>
  </form></details>"""

    actions = _target_actions(item, target, reviewer)
    return f"""<div class=card>
<div class=row style="justify-content:space-between;align-items:flex-start">
  <div><b>{esc(label)}</b> {draft_note}{account_line}</div>
  <span class="pill {cls}">{esc(STATUS_LABEL[target["status"]])}</span></div>
{problem_html}{details}
<div style="white-space:pre-wrap;margin-top:10px">{esc(target["body"])}</div>{limit_note}
{published_line}{error_line}{editor}{actions}
<div class=muted style="margin-top:8px">{esc(spec.api_note if spec else "")}</div></div>"""


def _target_actions(item, target, reviewer: bool) -> str:
    """Per-destination controls, rendered from the destination's own state.

    Offered on what the *state* permits, with the handler re-checking the acting user's
    authority. A button can therefore appear that the handler then refuses with a reason, and
    that is the better failure: hiding the control leaves a reviewer looking at a destination
    with nothing to click and no explanation of why.

    The one thing gated here is `reviewer`, because a viewer has no decisions to make at all and
    a row of buttons that all refuse is noise rather than information.
    """
    if not reviewer:
        return ""
    item_id, tid = item["id"], target["id"]
    out: list[str] = []
    status = target["status"]
    if status in REVIEWABLE:
        out.append(f"""<form method=post action="/admin/publishing/{item_id}/approve"
  style="display:inline-block;margin:0 6px 6px 0">
  <input type=hidden name=mode value=individual><input type=hidden name=target value="{tid}">
  <button class=ok>Approve</button></form>""")
        out.append(f"""<details style="margin:6px 0">
  <summary class=muted style="cursor:pointer">Request changes&hellip;</summary>
  <form method=post action="/admin/publishing/{item_id}/changes" style="margin-top:8px">
    <input type=hidden name=target value="{tid}">
    <label>What needs to change</label><textarea name=note rows=3 required></textarea>
    <button class=bad style="margin-top:8px">Request changes</button></form></details>""")
    if status == "approved":
        out.append(f"""<form method=post action="/admin/publishing/{item_id}/schedule"
  class=row style="margin:6px 0">
  <input type=hidden name=target value="{tid}">
  <input type="datetime-local" name=when style="width:auto">
  <button class=ghost>Schedule</button>
  </form>
<form method=post action="/admin/publishing/{item_id}/publish"
  style="display:inline-block;margin:0 6px 6px 0">
  <input type=hidden name=target value="{tid}"><button>Publish now</button></form>""")
    if status in RETRYABLE:
        out.append(f"""<form method=post action="/admin/publishing/{item_id}/retry"
  style="display:inline-block;margin:0 6px 6px 0">
  <input type=hidden name=target value="{tid}"><button class=ghost>Retry</button></form>""")
    if status not in ("published", "cancelled"):
        out.append(f"""<form method=post action="/admin/publishing/{item_id}/cancel"
  style="display:inline-block;margin:0 6px 6px 0">
  <input type=hidden name=target value="{tid}">
  <button class=bad>Cancel this destination</button></form>""")
    return f'<div style="margin-top:10px">{"".join(out)}</div>' if out else ""


_DECISION_LABEL = {"submitted": "prepared", "approved": "approved", "rejected": "rejected",
                   "changes_requested": "sent back", "scheduled": "scheduled",
                   "cancelled": "cancelled", "published": "published", "failed": "failed",
                   "blocked": "was blocked by a rule", "retried": "retried"}


def _history_row(row) -> str:
    """One decision. A bulk approval is marked as such, because "approved everything after one
    review" and "reviewed each separately" are different facts about the same statuses."""
    spec = media.PLATFORM_SPECS.get(row["platform"])
    scope = f' {esc(spec.label)}' if spec else " this item"
    bulk = " (bulk)" if row["mode"] == "bulk" else ""
    decision = esc(_DECISION_LABEL.get(row["decision"], row["decision"]))
    return (f'<tr><td class=muted style="white-space:nowrap">{esc(row["at"])}</td>'
            f'<td><b>{esc(row["who"])}</b> {decision}{scope}{bulk}'
            f'<div class=muted>{esc(row["note"])}</div></td></tr>')


def _history_card(item_id: int) -> str:
    rows = approval_history(item_id)
    items = "".join(_history_row(r) for r in rows)
    return ('<div class=card><b>Approval history</b>'
            '<div class=muted>Append-only. A decision is never edited or removed.</div>'
            '<table style="margin-top:8px">'
            + (items or '<tr><td class=muted>Nothing yet.</td></tr>') + '</table></div>')


@router.post("/admin/publishing/{item_id}/approve")
async def approve_route(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    mode = "bulk" if str(form.get("mode")) == "bulk" else "individual"
    targets = [t for t in form.getlist("target") if str(t).isdigit()]
    result = approve(item_id, user, target_ids=targets or None, mode=mode,
                     note=str(form.get("note") or ""))
    if not result["approved"] and result["refused"]:
        return RedirectResponse(
            f"/admin/publishing/{item_id}?error="
            + result["refused"][0]["reason"][:300].replace(" ", "+"), status_code=303)
    message = f"Approved+{len(result['approved'])}+destination(s)."
    if result["refused"]:
        message += f"+{len(result['refused'])}+could+not+be+approved."
    return RedirectResponse(f"/admin/publishing/{item_id}?msg={message}", status_code=303)


@router.post("/admin/publishing/{item_id}/changes")
async def changes_route(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    request_changes(item_id, user,
                    target_ids=[t for t in form.getlist("target") if str(t).isdigit()] or None,
                    note=str(form.get("note") or ""))
    return RedirectResponse(f"/admin/publishing/{item_id}?msg=Changes+requested.",
                            status_code=303)


@router.post("/admin/publishing/{item_id}/schedule")
async def schedule_route(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    schedule(item_id, user, when=_parse_when(str(form.get("when") or "")),
             target_ids=[t for t in form.getlist("target") if str(t).isdigit()] or None)
    return RedirectResponse(f"/admin/publishing/{item_id}?msg=Scheduled.", status_code=303)


@router.post("/admin/publishing/{item_id}/cancel")
async def cancel_route(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    result = cancel(item_id, user,
                    target_ids=[t for t in form.getlist("target") if str(t).isdigit()] or None,
                    note=str(form.get("note") or ""))
    message = f"Cancelled+{len(result['cancelled'])}."
    if result["already_published"]:
        message += "+Already+published+destinations+were+left+alone."
    return RedirectResponse(f"/admin/publishing/{item_id}?msg={message}", status_code=303)


@router.post("/admin/publishing/{item_id}/publish")
async def publish_route(item_id: int, request: Request, user=Depends(require_viewer)):
    """Publish now. Queued rather than run inline, so a slow platform does not hold the request.

    The approval gate is inside `publish_target`, not here: this route cannot bypass it, and
    neither can anything else.
    """
    org_id = require_org()
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot publish.")
    form = await request.form()
    wanted = {int(t) for t in form.getlist("target") if str(t).isdigit()}
    queued = 0
    for target in targets_of(item_id):
        if wanted and target["id"] not in wanted:
            continue
        if target["status"] not in PUBLISHABLE:
            continue
        # Same release the retry route performs, and for the same reason: a destination that was
        # published or failed once still holds `publish:<id>`, and without this the button does
        # nothing at all on a second use. Only finished jobs are released, so this cannot
        # duplicate a publish that is still in flight.
        release_publish_key(target["id"])
        jobs.enqueue("publish_target", {"target_id": target["id"]}, org_id=org_id,
                     idempotency_key=f"publish:{target['id']}", max_attempts=4)
        queued += 1
    audit("publish_requested", f"item #{item_id}", f"{queued} destination(s) queued")
    return RedirectResponse(
        f"/admin/publishing/{item_id}?msg={queued}+destination(s)+queued+for+publishing.",
        status_code=303)


@router.post("/admin/publishing/{item_id}/retry")
async def retry_route(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    form = await request.form()
    retried = retry(item_id, user,
                    target_ids=[t for t in form.getlist("target") if str(t).isdigit()] or None)
    return RedirectResponse(f"/admin/publishing/{item_id}?msg=Retrying+{retried}.",
                            status_code=303)


@router.post("/admin/publishing/target/{target_id}/edit")
async def edit_target_route(target_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot edit a destination.")
    form = await request.form()
    raw_tags = str(form.get("tags") or "")
    tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    before = one("""SELECT platform, options FROM social_platform_targets
                     WHERE id = %s AND org_id = %s""", (target_id, require_org()))
    options = (blog.options_from_form(before, form, tags)
               if before and before["platform"] == "blog" else None)
    result = edit_target(target_id, user, title=str(form.get("title") or ""),
                         body=str(form.get("body") or ""), tags=tags, options=options)
    target = one("SELECT item_id FROM social_platform_targets WHERE id = %s", (target_id,))
    message = "Saved."
    if result["approval_withdrawn"]:
        message = "Saved.+Its+approval+was+withdrawn+because+the+text+changed."
    return RedirectResponse(f"/admin/publishing/{target['item_id']}?msg={message}",
                            status_code=303)


@router.post("/admin/publishing/{item_id}/recheck")
async def recheck_route(item_id: int, request: Request, user=Depends(require_viewer)):
    require_org()
    if not is_reviewer(user):
        raise HTTPException(403, f"Your role ({user['role']}) cannot edit the shared text.")
    form = await request.form()
    result = recheck_compliance(item_id, user, body=str(form.get("body") or ""))
    message = "Compliance+passed." if result["ok"] else "Still+blocked+by+compliance."
    return RedirectResponse(f"/admin/publishing/{item_id}?msg={message}", status_code=303)


@router.post("/publishing/prepare", dependencies=[Depends(require_editor)])
async def prepare_from_asset(request: Request):
    """Create a reviewable item from a media asset. Posted from the asset detail page."""
    org_id = require_org()
    from .auth import current_user

    form = await request.form()
    asset_id = str(form.get("asset_id") or "")
    if not asset_id.isdigit():
        raise HTTPException(400, "Which asset?")
    asset = media.get_asset(int(asset_id), org_id)
    if asset is None:
        raise HTTPException(404, "No such asset.")
    item = create_item(org_id=org_id, creator=current_user(),
                       title=str(form.get("title") or asset["filename"]),
                       body=str(form.get("body") or ""),
                       platforms=[str(p) for p in form.getlist("platforms")],
                       asset_id=asset["id"])
    jobs.enqueue("publish_attach_variants", {"item_id": item["id"]}, org_id=org_id,
                 run_after_seconds=30, idempotency_key=f"attach:{item['id']}", max_attempts=10)
    return RedirectResponse(f"/admin/publishing/{item['id']}?msg=Prepared+for+review.",
                            status_code=303)


def _flash(msg: str, error: str) -> str:
    out = f'<div class=flash>{esc(msg)}</div>' if msg else ""
    return out + (f'<div class=badbox>{esc(error)}</div>' if error else "")
