"""Content through the existing publishing gate. An agent writes and submits; the publishing page is
where a person approves, and `content.check_publication` is how a claim of publication is checked."""
from __future__ import annotations

from fastapi import HTTPException

from ... import feedback, media, publishing
from ...common import save_draft
from ..schemas import arr, i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from .common import person, plain


def _draft(ctx: Context, args: dict) -> dict:
    row = save_draft("content", args["channel"], args["title"], args["body"], org_id=ctx.org_id)
    return {"draft_id": row["id"], "status": row["status"]}


def _submit(ctx: Context, args: dict) -> dict:
    unknown = sorted(set(args["platforms"]) - set(media.PLATFORM_SPECS))
    if unknown:
        raise ToolFailure("invalid_arguments", f"Unknown platform: {unknown[0]}.")
    try:
        item = publishing.create_item(org_id=ctx.org_id, creator=person(ctx), title=args["title"],
                                      body=args["body"], platforms=args["platforms"],
                                      note=f"Written by the {ctx.definition['name']} agent, task "
                                           f"{ctx.task['task_id']}. Not yet read by a person.")
    except HTTPException as exc:
        raise ToolFailure("rejected", str(exc.detail)) from None
    return {"item_id": item["id"], "status": item["status"],
            "review_link": f"/admin/publishing/{item['id']}"}


def publication(item_id: int, org_id: int) -> list[dict]:
    """Published means the platform gave us an id. A status alone is not evidence."""
    if publishing.get_item(item_id, org_id) is None:
        raise ToolFailure("not_found", "No such item.")
    return [{"platform": t["platform"], "status": t["status"],
             "verified": t["status"] == "published" and bool(t["external_post_id"]),
             "url": t["external_url"], "published_at": t["published_at"], "error": t["last_error"]}
            for t in publishing.targets_of(item_id)]


def _check(ctx: Context, args: dict) -> dict:
    return {"targets": plain(publication(args["item_id"], ctx.org_id))}


def _list(ctx: Context, args: dict) -> dict:
    rows = publishing.list_items(ctx.org_id, status=args.get("status", ""),
                                 limit=args.get("limit", 20))
    return {"items": plain([{k: r[k] for k in ("id", "title", "status", "scheduled_at", "created_at",
                                               "destinations", "published")} for r in rows])}


def _lessons(ctx: Context, args: dict) -> dict:
    text, versions = feedback.guidance(ctx.org_id, args["platforms"])
    return {"guidance": text, "playbook_versions": versions,
            "gap": "" if text else "Not enough scored posts to learn from yet."}


_platforms = arr(s(max=30), max=6, min=1)
for tool in (
    Tool("content.save_draft", "Save a draft for the review inbox. The compliance gate runs on it.",
         obj(("channel", "title", "body"), channel=s(enum=("x", "linkedin", "telegram", "reddit",
                                                           "blog", "instagram", "youtube",
                                                           "facebook", "threads", "email")),
             title=s(max=200, min=3), body=s(max=20_000, min=20)),
         {"draft_id": "integer", "status": "string"}, _draft, "marketing", mutates=True,
         min_autonomy=1),
    Tool("content.submit_for_publishing", "Put a post in the publishing queue, where a person "
                                          "approves each destination. This does not publish.",
         obj(("title", "body", "platforms"), title=s(max=200, min=3), body=s(max=20_000, min=20),
             platforms=_platforms), {"item_id": "integer", "status": "string",
                                     "review_link": "string"}, _submit, "marketing", mutates=True,
         min_autonomy=1, per_hour=30),
    Tool("content.list_items", "Items in the publishing queue.",
         obj((), status=s(max=40), limit=i(low=1, high=50)), {"items": "array"}, _list,
         "marketing"),
    Tool("content.check_publication", "Whether an item really was published: platform id and link.",
         obj(("item_id",), item_id=i(low=1)), {"targets": "array"}, _check, "marketing"),
    Tool("content.lessons", "What past posts on these platforms taught, from measured results.",
         obj(("platforms",), platforms=_platforms),
         {"guidance": "string", "playbook_versions": "object", "gap": "string"}, _lessons,
         "marketing"),
):
    register(tool)
