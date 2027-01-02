"""Contacts, partners and one-to-one outreach drafts.

Addresses are never returned to a model: a contact is named by id, and the mailer fills in the
address after approval. Approving a draft does not send it here; it joins the existing queue, which
checks suppression and the daily cap again when it sends.
"""
from __future__ import annotations

from ... import compliance
from ...common import save_draft
from ...db import one, q
from ..schemas import arr, i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from .common import home_org, plain

_OUTREACH_PER_DAY = 20


def _find(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    text = args.get("text", "")
    rows = q(r"""SELECT id, kind, name, platform, audience_size, language, topics, score, score_reason,
                        stage, source, email IS NOT NULL AS has_email, updated_at FROM contacts
                 WHERE (%s = '' OR name ILIKE %s OR %s = ANY(topics)) AND (%s = '' OR stage = %s)
                 ORDER BY score DESC NULLS LAST, id DESC LIMIT %s""",
             (text, f"%{text}%", text, args.get("stage", ""), args.get("stage", ""),
              args.get("limit", 20)))
    return {"contacts": plain(rows)}


def blocked(contact_id: int) -> str | None:
    """Why this contact must not be written to, or None."""
    row = one("SELECT email, stage FROM contacts WHERE id = %s", (contact_id,))
    if row is None:
        return "There is no such contact."
    if not row["email"]:
        return "The contact has no email address."
    if row["stage"] == "do_not_contact" or one("SELECT 1 FROM suppression WHERE email = %s",
                                               (row["email"].lower(),)):
        return "The contact asked not to be written to."
    if one("""SELECT 1 FROM drafts WHERE contact_id = %s AND channel = 'email'
              AND sent_at > now() - interval '7 days'""", (contact_id,)):
        return "The contact was written to in the last seven days."
    return None


def _contactable(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    why = blocked(args["contact_id"])
    return {"allowed": why is None, "reason": why or "No block found."}


def _partners(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    rows = q("""SELECT a.id, a.name, a.platform, a.kind, a.audience_size, a.status, a.created_at,
                       (SELECT count(*) FROM commissions c WHERE c.affiliate_id = a.id)
                         AS attributed_payments
                FROM affiliates a ORDER BY attributed_payments DESC, a.id DESC LIMIT %s""",
             (args.get("limit", 30),))
    return {"partners": plain(rows)}


def _add(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    row = one("""SELECT id FROM contacts WHERE channel_url = %s
                 OR (channel_url IS NULL AND lower(name) = lower(%s))""",
              (args.get("url") or None, args["name"]))
    if row is None:
        row = one("""INSERT INTO contacts (kind, name, channel_url, platform, topics, score,
                                           score_reason, stage, source)
                     VALUES (%s,%s,%s,%s,%s,%s,%s,'researched',%s) RETURNING id""",
                  (args["kind"], args["name"], args.get("url") or None, args.get("platform") or None,
                   args.get("topics", []), args["score"], args["reason"],
                   f"agent:{ctx.agent_key} task {ctx.task['task_id']} {args['source']}"[:300]))
    return {"contact_id": row["id"]}


def _draft(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    why = blocked(args["contact_id"])
    if why:
        raise ToolFailure("not_contactable", why)
    row = save_draft("outreach", "email", args["subject"], args["body"],
                     contact_id=args["contact_id"], org_id=ctx.org_id)
    return {"draft_id": row["id"], "status": row["status"]}


def _can_queue(ctx: Context, args: dict) -> str | None:
    row = one("SELECT * FROM drafts WHERE id = %s AND org_id = %s", (args["draft_id"], ctx.org_id))
    if row is None or row["channel"] != "email" or row["contact_id"] is None:
        return "There is no such outreach draft."
    if row["status"] != "pending":
        return f"The draft is already {row['status'].replace('_', ' ')}."
    if (row["subject"] or "") != args["subject"] or row["body"] != args["body"]:
        return "The draft's text is not the text given for approval."
    if not compliance.check(row["body"], "email", row["kind"]).ok:
        return "The draft no longer passes the compliance check."
    queued = one("""SELECT count(*) AS n FROM agent_tool_calls WHERE org_id = %s AND status = 'ok'
                    AND tool_key = 'crm.queue_outreach' AND created_at > now() - interval '1 day'""",
                 (ctx.org_id,))["n"]
    if queued >= _OUTREACH_PER_DAY:
        return "Today's outreach limit is reached."
    return blocked(row["contact_id"])


def _queue(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    if ctx.approved_by is None:
        raise ToolFailure("approval_required", "A person has to approve this.")
    row = one("""UPDATE drafts SET status = 'approved', decided_at = now(), decided_by = %s
                 WHERE id = %s AND status = 'pending' AND body = %s RETURNING id""",
              (ctx.approved_by, args["draft_id"], args["body"]))
    if row is None:
        raise ToolFailure("conflict", "The draft changed before it could be queued.")
    return {"queued": True}


_id = i(low=1)
for tool in (
    Tool("crm.find_contacts", "Search contacts. Addresses are not shown.",
         obj((), text=s(max=100), stage=s(max=30), limit=i(low=1, high=50)), {"contacts": "array"},
         _find, "sales", data_class="confidential", customer_sensitive=True),
    Tool("crm.check_contactable", "Whether a contact may be written to: opt-outs and recent mail.",
         obj(("contact_id",), contact_id=_id), {"allowed": "boolean", "reason": "string"},
         _contactable, "sales"),
    Tool("crm.list_partners", "Partners with status and attributed payments.",
         obj((), limit=i(low=1, high=100)), {"partners": "array"}, _partners, "sales",
         data_class="confidential"),
    Tool("crm.add_prospect", "Record a researched prospect with a score and the reason. No address.",
         obj(("kind", "name", "score", "reason", "source"), kind=s(enum=("creator", "partner", "lead")),
             name=s(max=150, min=2), url=s(max=300), platform=s(max=40),
             topics=arr(s(max=40, min=1), max=10), score=i(low=0, high=100),
             reason=s(max=600, min=10), source=s("Where you found it", max=300, min=3)),
         {"contact_id": "integer"}, _add, "sales", mutates=True, min_autonomy=1, per_hour=60),
    Tool("crm.draft_outreach", "Save one email draft for one contact. It waits for review.",
         obj(("contact_id", "subject", "body"), contact_id=_id, subject=s(max=150, min=5),
             body=s(max=5000, min=40)), {"draft_id": "integer", "status": "string"}, _draft, "sales",
         mutates=True, min_autonomy=1, per_hour=30),
    Tool("crm.queue_outreach", "Put one outreach draft in the send queue.",
         obj(("draft_id", "subject", "body"), draft_id=_id, subject=s(max=150),
             body=s("The draft's exact text", max=6000)), {"queued": "boolean"}, _queue, "sales",
         mutates=True, external=True, category="external", risk="high", min_autonomy=2,
         approval="always", per_hour=20, revalidate=_can_queue,
         summarise=lambda a: f"Email one contact (draft #{a['draft_id']}): {a['subject']}"),
):
    register(tool)
