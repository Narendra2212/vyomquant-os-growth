"""Internal coordination: tasks, people, documents, and the two ways a run ends."""
from __future__ import annotations

from ...db import one, q, tx
from .. import privacy
from ..schemas import arr, b, i, obj, s
from ..tool_registry import Context, Tool, ToolFailure, register
from .common import plain

_EVIDENCE = obj(("claim", "kind", "reference"),
                claim=s("What this supports", max=400, min=3),
                kind=s(enum=("tool_result", "child_task", "document", "calculation", "none")),
                reference=s("The tool name, 'task:<id>' or 'document:<id>' it came from", max=200))
RESULT_SCHEMA = obj(
    ("status", "summary", "criteria", "evidence", "statements", "recommendations"),
    status=s("partial when some criteria could not be met",
             enum=("completed", "partial", "blocked")),
    summary=s("Plain-language result, two to six sentences", max=4000, min=10),
    criteria=arr(obj(("criterion", "met", "evidence"), criterion=s(max=400, min=1), met=b(),
                     evidence=s("Why, naming the tool result that shows it", max=600)), max=20,
                 description="One entry for each acceptance criterion, in order"),
    evidence=arr(_EVIDENCE, max=40),
    statements=arr(obj(("text", "kind", "source"), text=s(max=800, min=3),
                       kind=s(enum=("fact", "allegation", "analysis", "speculation",
                                    "not_available")),
                       source=s("Tool, URL or document", max=300)), max=40,
                   description="Key findings, each labelled for what it is"),
    recommendations=arr(s(max=600, min=3), max=15,
                        description="Suggestions only; nothing here has been done"),
    flags=arr(s(max=40, min=2), max=6,
              description="Only when the task lists decision flags: the ones that apply"))


def _submit(ctx: Context, args: dict) -> dict:
    return {"accepted": True}


def _ask(ctx: Context, args: dict) -> dict:
    return {"recorded": True}


def _task_row(ctx: Context, task_id: int) -> dict:
    row = one("""SELECT a.task_id, t.title, a.task_type, a.state, a.state_reason, a.objective,
                        a.acceptance, a.inputs, a.outcome, a.verification, a.parent_task_id, a.risk,
                        i.agent_key, a.deadline_at
                 FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                 LEFT JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                 WHERE a.task_id = %s AND a.org_id = %s""", (task_id, ctx.org_id))
    if row is None:
        raise ToolFailure("not_found", "No such task in this organisation.")
    return row


def _read_task(ctx: Context, args: dict) -> dict:
    row = _task_row(ctx, args["task_id"])
    if privacy.CLASSES.index(one("SELECT data_class FROM agent_tasks WHERE task_id = %s",
                                 (args["task_id"],))["data_class"]) > privacy.CLASSES.index(
            ctx.task["data_class"]):
        raise ToolFailure("not_allowed", "That task holds more sensitive data than this one may.")
    return {"task": plain(row)}


def _list_tasks(ctx: Context, args: dict) -> dict:
    rows = q("""SELECT a.task_id, t.title, a.task_type, a.state, a.risk, i.agent_key, a.created_at,
                       a.updated_at
                FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                LEFT JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                WHERE a.org_id = %s AND (%s = '' OR a.state = %s) AND (%s = '' OR i.agent_key = %s)
                ORDER BY a.updated_at DESC LIMIT %s""",
             (ctx.org_id, args.get("state", ""), args.get("state", ""), args.get("agent_key", ""),
              args.get("agent_key", ""), args.get("limit", 20)))
    return {"tasks": plain(rows)}


def _human_tasks(ctx: Context, args: dict) -> dict:
    rows = q("""SELECT id, title, status, priority, category, due_at,
                       (due_at < now() AND closed_at IS NULL) AS overdue
                FROM tasks WHERE org_id = %s AND category IS DISTINCT FROM 'ai-company'
                  AND status NOT IN ('approved','rejected','revoked','cancelled')
                ORDER BY due_at NULLS LAST, id DESC LIMIT %s""", (ctx.org_id, args.get("limit", 30)))
    return {"tasks": plain(rows)}


def _create_children(ctx: Context, args: dict) -> dict:
    from .. import orchestrator

    try:
        ids = orchestrator.create_children(ctx, args["tasks"])
    except orchestrator.PlanError as exc:
        raise ToolFailure("invalid_plan", str(exc)) from None
    return {"children": ids}


def _note(ctx: Context, args: dict) -> dict:
    text = privacy.redact_text(args["text"])[0]
    with tx() as c:
        c.execute("""INSERT INTO task_updates (org_id, task_id, user_id, kind, body)
                     VALUES (%s,%s,NULL,'system',%s)""",
                  (ctx.org_id, ctx.task["task_id"], f"{ctx.definition['name']}: {text}"))
    return {"saved": True}


def _notify(ctx: Context, args: dict) -> dict:
    from ..observability import tell_owners

    sent = tell_owners(ctx.org_id, title=args["title"], body=args["body"],
                       link=f"/admin/company/activity/{ctx.task['task_id']}",
                       dedupe=f"agent-notify:{ctx.idempotency_key[:24]}")
    return {"recipients": sent}


REVIEWED_KINDS = frozenset({"legal_draft", "job_description", "policy_draft", "contract_draft",
                            "public_statement", "finance_report", "customer_reply", "outreach"})


def save_document(*, org_id: int, agent_key: str, kind: str, title: str, body: str,
                  task_id: int | None, run_id: int | None, data: dict | None = None,
                  classification: str = "internal") -> dict:
    import json

    clean = privacy.redact_text(body)[0]
    if kind in ("legal_draft", "contract_draft", "policy_draft"):
        clean = ("DRAFT FOR REVIEW BY A QUALIFIED PERSON. Not legal advice and not in force.\n\n"
                 + clean)
    return one("""INSERT INTO agent_artifacts (org_id, task_id, run_id, agent_key, kind, title, body,
                    data, classification, review)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, review""",
               (org_id, task_id, run_id, agent_key, kind, privacy.redact_text(title)[0][:300],
                clean[:60_000], json.dumps(privacy.redact(data or {})[0], default=str),
                classification, "needs_human_review" if kind in REVIEWED_KINDS else "not_required"))


DOCUMENT_KINDS = ("report", "decision_brief", "specification", "product_requirements", "test_plan",
                  "code_review", "runbook", "postmortem", "incident_report", "customer_reply",
                  "customer_guide", "campaign_plan", "content_brief", "seo_audit", "sales_brief",
                  "outreach", "finance_report", "legal_draft", "policy_draft", "contract_draft",
                  "regulatory_note", "job_description", "people_plan", "analysis",
                  "public_statement")


def _document(ctx: Context, args: dict) -> dict:
    row = save_document(org_id=ctx.org_id, agent_key=ctx.agent_key, kind=args["kind"],
                        title=args["title"], body=args["body"], task_id=ctx.task["task_id"],
                        run_id=ctx.run["id"], classification=ctx.task["data_class"])
    return {"document_id": row["id"], "review": row["review"]}


def _read_document(ctx: Context, args: dict) -> dict:
    row = one("""SELECT id, kind, title, body, review, classification, agent_key, created_at
                 FROM agent_artifacts WHERE id = %s AND org_id = %s""",
              (args["document_id"], ctx.org_id))
    if row is None or privacy.CLASSES.index(row["classification"]) > privacy.CLASSES.index(
            ctx.task["data_class"]):
        raise ToolFailure("not_found", "No such document for this task.")
    return {"document": plain(row)}


def _workforce(ctx: Context, args: dict) -> dict:
    rows = q("""SELECT agent_key, name, department, mission, status, config->'task_types' AS task_types
                FROM agent_definitions WHERE org_id = %s AND (%s = '' OR department = %s)
                ORDER BY department, agent_key""",
             (ctx.org_id, args.get("department", ""), args.get("department", "")))
    return {"agents": plain(rows)}


CHILD = obj(("key", "agent_key", "title", "objective", "acceptance", "depends_on"),
            key=s("Short unique name inside this plan", max=40, pattern=r"[a-z][a-z0-9_]{0,39}"),
            agent_key=s("An agent from company.list_agents", max=60),
            title=s(max=200, min=5), objective=s("The outcome wanted, with the facts needed",
                                                 max=3000, min=20),
            acceptance=arr(s(max=400, min=5), max=8, min=1),
            depends_on=arr(s(max=40), max=8, description="Keys of tasks that must finish first"))

for tool in (
    Tool("company.submit_result", "Finish the task. Call this once, last, with the whole result.",
         RESULT_SCHEMA, {"accepted": "boolean"}, _submit, "executive", per_hour=10_000),
    Tool("company.request_human",
         "Stop and hand the task to a person when you lack information, access or authority.",
         obj(("question", "why"), question=s(max=1000, min=5), why=s(max=1000, min=5)),
         {"recorded": "boolean"}, _ask, "executive", per_hour=10_000),
    Tool("company.read_task", "Read one agent task: state, result and verification.",
         obj(("task_id",), task_id=i("Task id", low=1)), {"task": "object"}, _read_task,
         "executive"),
    Tool("company.list_tasks", "List agent tasks, newest change first.",
         obj((), state=s(max=30), agent_key=s(max=60), limit=i(low=1, high=50)),
         {"tasks": "array"}, _list_tasks, "executive"),
    Tool("company.list_human_tasks", "List the team's open tasks that people own.",
         obj((), limit=i(low=1, high=50)), {"tasks": "array"}, _human_tasks, "executive"),
    Tool("company.list_agents", "List the agents, what each does and whether it is active.",
         obj((), department=s(max=40)), {"agents": "array"}, _workforce, "executive"),
    Tool("company.create_child_tasks",
         "Split this task into child tasks for other agents. You continue when they have all "
         "finished, with their verified results. Use it only for work another role must do.",
         obj(("tasks",), tasks=arr(CHILD, max=25, min=1)), {"children": "array"}, _create_children,
         "executive", mutates=True, min_autonomy=1, per_hour=60),
    Tool("company.add_note", "Add a progress note to this task's timeline.",
         obj(("text",), text=s(max=1500, min=3)), {"saved": "boolean"}, _note, "executive",
         mutates=True, min_autonomy=1),
    Tool("company.notify_owner", "Notify the company's owners and admins inside Growth OS.",
         obj(("title", "body"), title=s(max=150, min=5), body=s(max=1500, min=5)),
         {"recipients": "integer"}, _notify, "executive", mutates=True, min_autonomy=1, per_hour=20),
    Tool("company.save_document",
         "Save a document this task produces. Legal, hiring, finance, customer-facing and public "
         "documents are held for a person to review.",
         obj(("kind", "title", "body"), kind=s(enum=DOCUMENT_KINDS), title=s(max=300, min=3),
             body=s("Markdown", max=20_000, min=20)),
         {"document_id": "integer", "review": "string"}, _document, "executive", mutates=True,
         min_autonomy=1),
    Tool("company.read_document", "Read a document an agent saved.",
         obj(("document_id",), document_id=i(low=1)), {"document": "object"}, _read_document,
         "executive"),
):
    register(tool)
