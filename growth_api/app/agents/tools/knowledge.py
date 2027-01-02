"""Company knowledge: the maintained knowledge base, product facts and reviewed memory."""
from __future__ import annotations

from ... import compliance, knowledge
from .. import memory, privacy
from ..schemas import i, obj, s
from ..tool_registry import Context, Tool, register
from .common import plain


def _classes(ctx: Context) -> set[str]:
    """Nothing above the task's own class: memory must not widen what a task may see."""
    top = privacy.CLASSES.index(ctx.task["data_class"])
    return {c for c in privacy.CLASSES[: top + 1] if c not in privacy.NEVER_SEND}


def _search(ctx: Context, args: dict) -> dict:
    hits = memory.search(ctx.org_id, args["query"], classes=_classes(ctx),
                         namespaces=ctx.definition["config"]["memory"], limit=args.get("limit", 6))
    sections = knowledge.select(args["query"], args.get("channel", ""), budget=6000)
    return {"reviewed_memory": plain([{k: h[k] for k in (
                "id", "title", "body", "fact_type", "source_kind", "source_ref", "created_at")}
                for h in hits]),
            "knowledge_base": [{"title": x.title, "source": x.source, "text": x.text()[:2500]}
                               for x in sections]}


def _propose(ctx: Context, args: dict) -> dict:
    from ..tool_executor import is_tainted

    row = memory.propose(org_id=ctx.org_id, namespace=ctx.definition["config"]["memory"][0],
                         title=args["title"], body=args["body"], fact_type=args["fact_type"],
                         source_kind=args["source_kind"], source_ref=args["source_ref"],
                         agent_key=ctx.agent_key, task_id=ctx.task["task_id"],
                         tainted=is_tainted(ctx.task["task_id"]),
                         classification=ctx.task["data_class"]
                         if ctx.task["data_class"] not in privacy.NEVER_SEND else "confidential")
    return {"memory_id": row["id"], "status": row["status"]}


def _compliance(ctx: Context, args: dict) -> dict:
    found = compliance.check(args["text"], args["channel"])
    return {"ok": found.ok, "findings": plain(found.as_dict())}


register(Tool("knowledge.search",
              "Search product facts, brand rules, company policies and reviewed memory. Each hit "
              "says what kind of fact it is.",
              obj(("query",), query=s(max=300, min=2), channel=s(max=30), limit=i(low=1, high=12)),
              {"reviewed_memory": "array", "knowledge_base": "array"}, _search, "data"))
register(Tool("knowledge.propose_memory",
              "Propose something worth remembering. Summaries, hypotheses and outside claims wait "
              "for a person; an observation of what you saw is stored at once, unless you read outside text.",
              obj(("title", "body", "fact_type", "source_kind", "source_ref"),
                  title=s(max=200, min=5), body=s(max=4000, min=10),
                  fact_type=s(enum=memory.AGENT_FACT_TYPES), source_kind=s(max=60, min=2),
                  source_ref=s("Where it came from: a tool result, task or URL", max=400, min=2)),
              {"memory_id": "integer", "status": "string"}, _propose, "data", mutates=True,
              min_autonomy=1, per_hour=60))
register(Tool("knowledge.check_claims",
              "Run the compliance gate on text: banned claims, missing disclosures, unsupported "
              "product facts.",
              obj(("text", "channel"), text=s(max=20_000, min=2), channel=s(max=30, min=1)),
              {"ok": "boolean", "findings": "object"}, _compliance, "legal"))
