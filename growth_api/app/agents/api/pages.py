"""The AI Company pages. Each reads the same services as the API and adds no rule of its own."""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ...auth import ROLE_RANK, audit
from ...common import require_admin, require_editor, require_manager, require_owner, require_viewer
from ...db import one, q
from ...orgs import require_org
from ...ui import esc
from .. import (approvals, config, definitions, feed, lifecycle, memory, model_router, observability,
                orchestrator, policy_engine, providers, registry, service, task_instances, tool_registry,
                workflows)
from ..tools import finance, metrics, ops
from . import widgets as w
from .rest import ERRORS, refuse

router = APIRouter(include_in_schema=False)
ROOT = w.ROOT
HTML = HTMLResponse


def _go(path: str, msg: str = "", error: str = "") -> RedirectResponse:
    tail = f"?msg={msg}" if msg else f"?error={quote(error[:400])}" if error else ""
    return RedirectResponse(f"{ROOT}{path}{tail}", 303)


def _can(user: dict, role: str) -> bool:
    return ROLE_RANK[user["role"]] >= ROLE_RANK[role]


def _off() -> str:
    """One banner that says what the system will and will not do right now."""
    if not config.runtime_enabled():
        return ('<div class=warnbox><b>The AI Company is switched off.</b> You can look around, but '
                "tasks are refused. An admin can turn it on in Content pipeline, Setup.</div>")
    if not config.execution_enabled():
        return ("<div class=warnbox><b>Agents are not running.</b> Tasks can be created and wait "
                "until execution is turned on.</div>")
    if config.flag("AGENT_MOCK_PROVIDER"):
        return ("<div class=warnbox><b>A mock model is in use.</b> Results here are not real work."
                "</div>")
    return ""


# ----------------------------------------------------------------------------- 1. overview

@router.get(ROOT, response_class=HTML)
def overview(user=Depends(require_viewer), msg: str = "", error: str = ""):
    org = require_org()
    found = service.overview(org, user)
    states = found["task_states"]
    working = sum(states.get(s, 0) for s in service.ACTIVE)
    cards = (w.kpi("Waiting for your decision", str(found["approvals_waiting"]), "approvals",
                   f"{ROOT}/approvals")
             + w.kpi("Need a person", str(states.get("needs_human", 0)), "agent tasks",
                     f"{ROOT}/activity?state=needs_human")
             + w.kpi("In progress", str(working), "agent tasks", f"{ROOT}/activity?state=open")
             + w.kpi("Completed", str(states.get("completed", 0)), "checked, last 7 days",
                     f"{ROOT}/activity?state=completed")
             + w.kpi("Failed or expired", str(states.get("failed", 0) + states.get("expired", 0)),
                     "last 7 days", f"{ROOT}/activity?state=failed")
             + w.kpi("Agents active", f"{found['agents']['active']} of {found['agents']['total']}",
                     "definitions", f"{ROOT}/agents"))
    stops = "".join(f"<li>{esc(w.label(s['scope']))}: {esc(s['target'])}. {esc(s['reason'])}</li>"
                    for s in found["stops"])
    stops = f'<div class=badbox><b>Stopped</b><ul>{stops}</ul></div>' if stops else ""
    problems = "".join(f"<li>{esc(p)}</li>" for p in found["problems"])
    problems = f'<div class=warnbox><b>Settings to fix</b><ul>{problems}</ul></div>' if problems else ""
    brief = one("""SELECT a.task_id, a.outcome, a.finished_at, a.data_class FROM agent_tasks a
                   JOIN agent_workflow_runs r ON r.id = a.workflow_run_id
                   WHERE a.org_id = %s AND a.step_key = 'brief' AND r.workflow_key = 'daily_briefing'
                     AND a.state = 'completed' ORDER BY a.finished_at DESC LIMIT 1""", (org,))
    if brief and service.can_read(user, brief["data_class"]):
        said = (f'<div class=prose>{esc(brief["outcome"]["summary"])}</div><p class=muted>Written by the '
                f'Chief of Staff agent, {w.when(brief["finished_at"])}. '
                f'<a href="{ROOT}/activity/{brief["task_id"]}">Evidence</a></p>')
    else:
        said = ("<div class=empty>No briefing yet. Start one under Projects and tasks, or turn on "
                "schedules.</div>")
    figures = w.metrics_table(found["metrics"]) if found["metrics"] is not None else \
        "<div class=empty>Company figures are visible to managers and above.</div>"
    rows, _ = service.tasks(org, state="waiting", size=8)
    return w.page("AI Company", "overview", f"""{_off()}{stops}{problems}<div class=six>{cards}</div>
<h2>Latest briefing</h2><div class=card>{said}</div>
<h2>Needs attention</h2><div class=card>{w.task_rows(rows)}</div>
<h2>Company figures</h2><div class=card>{figures}</div>""", msg=msg, error=error)


# ----------------------------------------------------------------------------- 15. console

_EXAMPLES = ("What needs my approval?", "What is running?", "How much have we spent today?",
             "Give me the daily briefing", "Reconcile last week's payments",
             "Write a guide for connecting an exchange")


@router.get(f"{ROOT}/console", response_class=HTML)
def console(user=Depends(require_viewer), q_: str = Query("", alias="q", max_length=3000),
            error: str = ""):
    org = require_org()
    shown = ""
    if q_.strip():
        plan = service.interpret(org, q_)
        if plan["kind"] == "question":
            got = service.answer(org, user, plan["question"])
            items = "".join(f"<li>{esc(i)}</li>" for i in got.get("items", []))
            shown = (f'<div class=card role=status><p class=prose>{esc(got["answer"])}</p>'
                     f'{f"<ul>{items}</ul>" if items else ""}<p class=muted>Read from '
                     f'{esc(got["source"] or "nothing")}. '
                     + (f'<a href="{got["link"]}">Open</a>' if got["link"] else "") + "</p></div>")
        else:
            if plan["kind"] == "workflow":
                what = w.facts([("Starts", f"<b>{esc(plan['name'])}</b>"),
                                ("Purpose", esc(plan["purpose"])),
                                ("Tasks", f"{plan['steps']}, each with its own agent instance"),
                                ("People decide", esc("; ".join(plan["gates"]) or "Nothing outside is "
                                                      "changed"))])
                button = "Start workflow"
            else:
                what = w.facts([("Creates", "One task with one owner"),
                                ("Owner", f"<b>{esc(plan['agent'])}</b>"),
                                ("Does", esc(plan["mission"])), ("Why", esc(plan["reason"]))])
                button = "Create task"
            note = f'<div class=warnbox>{esc(plan["note"])}</div>' if plan["note"] else ""
            act = (f'<form method=post action="{ROOT}/console/start"><input type=hidden name=text '
                   f'value="{esc(q_)}"><button>{button}</button></form>') if _can(user, "editor") else \
                "<p class=muted>Editors and above can start work.</p>"
            shown = f"<div class=card role=status><h2>This is what will happen</h2>{what}{note}" \
                    f'<div style="margin-top:14px">{act}</div></div>'
    chips = "".join(f'<a class=chip href="{ROOT}/console?q={quote(e)}">{esc(e)}</a>' for e in _EXAMPLES)
    return w.page("Company console", "console", f"""{_off()}<div class=card>
<form method=get action="{ROOT}/console">{w.text("q", "Ask a question or describe the work", q_, rows=3,
                                                 required=True)}
<button>Continue</button></form><p style="margin-bottom:0">{chips}</p></div>{shown}""", error=error)


@router.post(f"{ROOT}/console/start")
def run_command(text: str = Form(..., min_length=3, max_length=3000), user=Depends(require_editor)):
    try:
        done = service.command(require_org(), user, text)
    except ERRORS as exc:
        return _go("/console", error=refuse(exc).detail)
    if done["kind"] == "question":
        return RedirectResponse(f"{ROOT}/console?q={quote(text)}", 303)
    msg = "exists" if not done["created"] else "started" if done["kind"] == "workflow" else "created"
    return _go(f"/activity/{done['task_id']}", msg)


# ----------------------------------------------------------------------------- 6. approvals

@router.get(f"{ROOT}/approvals", response_class=HTML)
def inbox(user=Depends(require_viewer), status: str = "pending", risk: str = "",
          page: int = Query(1, ge=1, le=10_000), msg: str = "", error: str = ""):
    if not _can(user, "manager"):
        return w.page("Approvals", "approvals",
                      "<div class=empty>Managers and above see approval requests.</div>")
    rows = approvals.inbox(require_org(), status="" if status == "all" else status, risk=risk, limit=26,
                           offset=(page - 1) * 25)
    more, rows = len(rows) > 25, rows[:25]
    states = [("pending", "Waiting"), ("approved", "Approved, not yet run"), ("executed", "Carried out"),
              ("rejected", "Rejected"), ("expired", "Expired"), ("invalidated", "Void"),
              ("cancelled", "Withdrawn"), ("all", "All")]
    risks = [("", "Any risk"), *[(r, r.capitalize()) for r in ("low", "medium", "high", "critical")]]
    listing = w.table(["Request", "Asked by", "Risk", "Status", "Asked", "Expires"], [
        [f'<a href="{ROOT}/approvals/{r["id"]}">{esc(r["summary"])}</a>'
         f'<div class=muted>{esc(r["task_title"])}</div>',
         esc(r["agent_name"] or r["requested_by_agent"]), w.pill(r["risk"]), w.pill(r["status"]),
         w.when(r["requested_at"]), w.when(r["expires_at"])] for r in rows],
        "Nothing is waiting for a decision." if status == "pending" else "No requests match.")
    links = f'<p class=row>{f"""<a class="btn ghost" href="{ROOT}/approvals?status={esc(status)}&risk={esc(risk)}&page={page - 1}">Previous</a>""" if page > 1 else ""}' \
            f'{f"""<a class="btn ghost" href="{ROOT}/approvals?status={esc(status)}&risk={esc(risk)}&page={page + 1}">Next</a>""" if more else ""}</p>'
    return w.page("Approvals", "approvals", w.filters(
        f"{ROOT}/approvals", w.select("status", "Status", states, status),
        w.select("risk", "Risk", risks, risk)) + f"<div class=card>{listing}{links}</div>"
        "<p class=muted>Posts waiting for review are in Content pipeline, Review.</p>", msg=msg,
        error=error)


@router.get(f"{ROOT}/approvals/{{approval_id}}", response_class=HTML)
def approval(approval_id: int, user=Depends(require_manager), error: str = ""):
    org = require_org()
    if one("SELECT 1 FROM agent_approvals WHERE id = %s AND org_id = %s", (approval_id, org)) is None:
        raise HTTPException(404, "There is no such request.")
    row = approvals.current(approval_id)
    task = one("SELECT title FROM tasks WHERE id = %s", (row["task_id"],))
    by = one("SELECT name FROM users WHERE id = %s", (row["decided_by"],)) if row["decided_by"] else None
    ok, why = policy_engine.may_approve(user, row)
    body = "".join(f"<h3>{esc(w.label(k))}</h3><pre class=code>{esc(v)}</pre>" if isinstance(v, str)
                   else f"<h3>{esc(w.label(k))}</h3>{w.data(v)}" for k, v in sorted(row["args"].items(), key=lambda kv: len(str(kv[1]))))
    if row["status"] != "pending":
        act = w.facts([("Decision", w.pill(row["status"])), ("By", esc(by["name"] if by else "nobody")),
                       ("When", w.when(row["decided_at"])), ("Comment", esc(row["comment"] or "none"))])
    elif not ok:
        act = f"<p>{esc(why)}</p>"
    else:
        act = f"""<form method=post action="{ROOT}/approvals/{approval_id}">
<input type=hidden name=payload_hash value="{esc(row["payload_hash"])}">
{w.text("comment", "Comment (needed to reject)", rows=2, limit=1000)}
<div class=row><button class=ok name=decision value=approved>Approve this exact action</button>
<button class=bad name=decision value=rejected>Reject</button></div></form>"""
    return w.page(row["summary"], "approvals", f"""<div class=card>{w.facts([
        ("Status", w.pill(row["status"])), ("Risk", w.pill(row["risk"])),
        ("Asked by", f'{esc(w.label(row["requested_by_agent"]))}, for '
                     f'<a href="{ROOT}/activity/{row["task_id"]}">{esc(task["title"])}</a>'),
        ("What it does", esc(row["impact"])), ("Why", esc(row["reason"])),
        ("Read first", esc(", ".join(e["tool"] for e in row["evidence"]) or "no evidence was read")),
        ("Who may approve", esc(f"{row['min_role']} and above")), ("Expires", w.when(row["expires_at"])),
        ("Fingerprint", f"<code>{esc(row['payload_hash'][:16])}</code>")])}</div>
<h2>Exactly what will be sent</h2><div class=card>{body}</div><h2>Your decision</h2>
<div class=card>{act}</div>""", error=error)


@router.post(f"{ROOT}/approvals/{{approval_id}}")
def decide(approval_id: int, decision: str = Form(...), payload_hash: str = Form(..., max_length=64),
           comment: str = Form("", max_length=1000), user=Depends(require_manager)):
    if one("SELECT 1 FROM agent_approvals WHERE id = %s AND org_id = %s",
           (approval_id, require_org())) is None:
        raise HTTPException(404, "There is no such request.")
    try:
        approvals.decide(approval_id, user, decision, comment, expected_hash=payload_hash or "missing")
    except approvals.ApprovalError as exc:
        return _go(f"/approvals/{approval_id}", error=str(exc))
    orchestrator.handle_events()
    return _go("/approvals", decision)


# ----------------------------------------------------------------------------- 3. activity

@router.get(f"{ROOT}/activity", response_class=HTML)
def activity(user=Depends(require_viewer), state: str = "", agent: str = "", department: str = "",
             search: str = Query("", max_length=100), page: int = Query(1, ge=1, le=10_000),
             msg: str = "", error: str = ""):
    rows, total = service.tasks(require_org(), state=state, agent=agent, department=department,
                                text=search, page=page)
    states = [("", "Any state"), ("open", "Open"), ("waiting", "Waiting for a person"),
              ("ended", "Ended"), *[(s, w.label(s).capitalize()) for s in lifecycle.ALLOWED]]
    return w.page("Agent activity", "activity", _off() + w.filters(
        f"{ROOT}/activity", w.text("search", "Title or number", search, limit=100),
        w.select("state", "State", states, state),
        w.select("department", "Department", w.departments(), department),
        *([f'<input type=hidden name=agent value="{esc(agent)}">'] if agent else []))
        + f"<div class=card>{w.task_rows(rows)}"
        + w.pager(f"{ROOT}/activity", page, service.PAGE, total, state=state, agent=agent,
                  department=department, search=search) + "</div>", msg=msg, error=error)


def _result(task: dict) -> str:
    """Facts, suggestions, waiting work and completed work, kept apart."""
    out = task["outcome"]
    if not out:
        return "<div class=empty>No result yet.</div>"
    kinds = {"fact": "Facts", "allegation": "Allegations", "analysis": "Analysis",
             "speculation": "Speculation", "not_available": "Not available"}
    parts = [f'<div class=prose>{esc(out.get("summary", ""))}</div>']
    if out.get("flags"):
        parts.append(f'<p>{"".join(w.pill(f) for f in out["flags"])}</p>')
    for kind, title in kinds.items():
        found = [x for x in out.get("statements", []) if x["kind"] == kind]
        if found:
            items = "".join(f'<li>{esc(x["text"])}'
                            + (f' <span class=muted>({esc(x["source"])})</span>' if x["source"] else "")
                            + "</li>" for x in found)
            parts.append(f"<h3>{title}</h3><ul>{items}</ul>")
    if out.get("recommendations"):
        items = "".join(f"<li>{esc(r)}</li>" for r in out["recommendations"])
        parts.append(f"<h3>Suggestions</h3><p class=muted>Nothing here has been done.</p><ul>{items}</ul>")
    return "".join(parts)


def _proof(task: dict, found: dict) -> str:
    out, check = task["outcome"] or {}, task["verification"] or {}
    rows = [[esc(c["criterion"]), w.pill("pass" if c["met"] else "fail").replace(">pass<", ">met<")
             .replace(">fail<", ">not met<"), esc(c["evidence"])] for c in out.get("criteria", [])]
    parts = [w.table(["Criterion", "Result", "Evidence"], rows or [
        [esc(a), '<span class=muted>not checked yet</span>', ""] for a in task["acceptance"]],
        "No criteria.")]
    if check:
        parts.append(f"<p>Verdict {w.pill(check['verdict'])} by {esc(w.EVALUATORS.get(check['evaluator'], w.label(check['evaluator'])))}"
                     + (f", {esc(check['by'])}" if check.get("by") else "") + "</p>")
        problems = "".join(f"<li>{esc(p)}</li>" for p in check.get("problems", []))
        parts.append(f"<ul>{problems}</ul>" if problems else "")
    if out.get("evidence"):
        parts.append(w.table(["Claim", "Evidence"], [
            [esc(e["claim"]), f"<code>{esc(e['reference'])}</code> <span class=muted>"
                              f"{esc(w.label(e['kind']))}</span>"] for e in out["evidence"]], ""))
    if found["evaluations"]:
        parts.append("<details><summary>All checks</summary>" + w.table(
            ["Checked by", "Verdict", "Note", "When"],
            [[esc(w.EVALUATORS.get(e["evaluator"], w.label(e["evaluator"]))), w.pill(e["verdict"]), esc(e["note"][:300]),
              w.when(e["created_at"])] for e in found["evaluations"]], "") + "</details>")
    return "".join(parts)


def _controls(task: dict, user: dict, org: int) -> str:
    """Only what this person may do to a task in this state."""
    if not _can(user, "manager"):
        return ""
    tid, state, forms = task["task_id"], task["state"], []
    url = f"{ROOT}/activity/{tid}"
    if state in ("needs_human", "failed", "expired", "retry_wait", "partially_completed"):
        forms.append(f"""<form method=post action="{url}/retry"><h3>Try again</h3>
{w.text("note", "Answer or extra facts for the agent", rows=3)}<button>Start another attempt</button></form>""")
    if state == "needs_human":
        forms.append(f"""<form method=post action="{url}/resolve"><h3>Record your own result</h3>
{w.text("note", "What the result is and how you checked it", rows=3, required=True)}
<button class=ok>Mark as completed by me</button></form>""")
    if state not in ("completed", "cancelled") and task["execution_mode"] == "model":
        people = [("", "Choose an agent"), *[(r["agent_key"], r["name"]) for r in registry.listing(
            org, status="active")]]
        forms.append(f"""<form method=post action="{url}/reassign"><h3>Change owner</h3>
{w.select("agent_key", "New owner", people)}{w.text("reason", "Why", required=True, limit=500)}
<button class=ghost>Reassign</button></form>""")
    if state not in lifecycle.TERMINAL:
        forms.append(f"""<form method=post action="{url}/cancel"><h3>Cancel</h3>
{w.text("reason", "Why", required=True, limit=500)}<button class=bad>Cancel this task and its child tasks</button></form>""")
    return "<h2>Steer this task</h2><div class=two>" + "".join(
        f"<div class=card>{f}</div>" for f in forms) + "</div>" if forms else ""


def _event_text(e: dict) -> str:
    d = e["detail"] or {}
    if e["kind"] == "state":
        return f"{w.pill(e['to_state'])} {esc(d.get('reason', ''))}"
    more = ", ".join(f"{w.label(k)}: {v}" for k, v in d.items() if k != "payload_hash")
    return f"<b>{esc(w.label(e['kind']).capitalize())}</b> <span class=muted>{esc(more[:300])}</span>"


@router.get(f"{ROOT}/activity/{{task_id}}", response_class=HTML)
def task_page(task_id: int, user=Depends(require_viewer), msg: str = "", error: str = ""):
    org = require_org()
    task = one("""SELECT a.*, t.title, u.name AS asked_by FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                  LEFT JOIN users u ON u.id = t.created_by WHERE a.task_id = %s AND a.org_id = %s""",
               (task_id, org))
    if task is None:
        raise HTTPException(404, "There is no such task.")
    found = observability.timeline(task_id)
    mine = next((i for i in found["instances"] if i["is_current"]), None)
    agent = registry.get(org, mine["agent_key"]) if mine else None
    allowed = service.can_read(user, task["data_class"])
    about = w.facts([
        ("State", f"{w.pill(task['state'])} {esc(task['state_reason'])}"),
        ("Owner", f'<a href="{ROOT}/agents/{esc(agent["agent_key"])}">{esc(agent["name"])}</a>'
         if agent else "none"),
        ("Instance", f"<code>{esc(mine['instance_key'])}</code> <span class=muted>for this task only, "
                     f"definition version {mine['definition_version']}</span>" if mine else "none"),
        ("Why this agent", esc(mine["assignment_reason"]) if mine else ""),
        ("Runs as", {"model": "an AI agent", "deterministic": "code, no model",
                     "rollup": "code, from its steps' results"}[task["execution_mode"]]),
        ("Asked by", f"{esc(task['asked_by'])} <span class=muted>{esc(task['source'])}</span>"),
        ("Risk and data", f"{w.pill(task['risk'])} {w.pill(task['data_class'])}"),
        ("Spent", f"{w.money(task['spent_usd'])} of {w.money(task['budget_usd'])}, estimated"),
        ("Deadline", w.when(task["deadline_at"]) if task["deadline_at"] else "none"),
        *([("Part of", f'<a href="{ROOT}/activity/{task["parent_task_id"]}">'
                       f'#{task["parent_task_id"]}</a>')] if task["parent_task_id"] else [])])
    kids = orchestrator.children(task_id)
    below = "<h2>Child tasks</h2><div class=card>" + w.table(["Task", "Agent", "State", "Result"], [
        [f'<a href="{ROOT}/activity/{k["task_id"]}">#{k["task_id"]} {esc(k["title"])}</a>',
         esc(w.label(k["agent_key"])), f"{w.pill(k['state'])} <span class=muted>"
                                       f"{esc(k['state_reason'][:120])}</span>",
         esc(str((k["outcome"] or {}).get("summary", ""))[:200]) if allowed else ""]
        for k in kids], "") + "</div>" if kids else ""
    asks = "".join(f'<li><a href="{ROOT}/approvals/{a["id"]}">{esc(a["summary"])}</a> '
                   f'{w.pill(a["status"])}</li>' for a in found["approvals"])
    asks = f"<h2>Approvals</h2><div class=card><ul>{asks}</ul></div>" if asks else ""
    docs = "".join(f'<li><a href="{ROOT}/documents/{d["id"]}">{esc(d["title"])}</a> '
                   f'<span class=muted>{esc(w.label(d["kind"]))}</span> {w.pill(d["review"])}</li>'
                   for d in found["documents"])
    docs = f"<h2>Documents</h2><div class=card><ul>{docs}</ul></div>" if docs else ""
    runs = w.table(["Attempt", "Status", "Model", "Turns", "Tool calls", "Tokens in, out", "Cost",
                    "Ended"], [
        [str(r["attempt"]), w.pill(r["status"]) + (f"<div class=muted>{esc(r['error_detail'])}</div>"
                                                  if r["error_detail"] and allowed else ""),
         esc(f"{r['provider']} {r['model']}" if r["model"] else "none"), str(r["steps"]),
         str(r["tool_calls"]), f"{r['input_tokens']:,}, {r['output_tokens']:,}", w.money(r["cost_usd"]),
         w.when(r["finished_at"]) if r["finished_at"] else "not yet"] for r in found["runs"]],
        "It has not run yet.")
    used = w.table(["Tool", "Outcome", "What was asked", "When"], [
        [f"<code>{esc(c['tool_key'])}</code>" + (" <span class=muted>changes something</span>"
                                                if c["mutates"] else ""),
         w.pill(c["status"]) + (f"<div class=muted>{esc((c['error_detail'] or '')[:200])}</div>"
                                if c["error_detail"] and allowed else ""),
         f"<details><summary>Arguments and result</summary>{w.data(c['args'])}{w.data(c['result'])}"
         "</details>" if allowed else "<span class=muted>hidden</span>", w.when(c["created_at"])]
        for c in found["calls"]], "No tool was used.")
    events = "".join(f"<li><span class=muted>{w.when(e['created_at'])}</span><span>{_event_text(e)}"
                     f'<span class=muted> {esc(e["user_name"] or w.label(e["actor"] or e["actor_kind"]))}'
                     "</span></span></li>" for e in found["events"])
    owners = w.table(["Instance", "Agent", "Assigned because", "By", "Status"], [
        [f"<code>{esc(str(i['instance_key'])[:8])}</code>", esc(w.label(i["agent_key"])),
         esc(i["assignment_reason"]), esc(i["assigned_by_name"] or "the system"), w.pill(i["status"])]
        for i in found["instances"]], "")
    hidden = "<div class=empty>Managers and above can read the content of this task.</div>"
    return w.page(f"#{task_id} {task['title']}", "activity", f"""<div class=card>{about}</div>
<h2>Request</h2><div class=card><div class=prose>{esc(task["objective"])}</div>{
    f"<details><summary>Inputs</summary>{w.data(task['inputs'])}</details>" if task["inputs"] and allowed else ""}</div>
<h2>Result</h2><div class=card>{_result(task) if allowed else hidden}</div>
<h2>Verification</h2><div class=card>{_proof(task, found) if allowed else hidden}</div>
{asks}{docs}{below}{_controls(task, user, org)}
<h2>Attempts</h2><div class=card>{runs}</div><h2>Tools used</h2><div class=card>{used}</div>
<h2>Owners</h2><div class=card>{owners}</div>
<h2>Timeline</h2><div class=card><ol class=tl>{events}</ol></div>""", msg=msg, error=error)


def _act(task_id: int, msg: str, fn, *args, **kw) -> RedirectResponse:
    org = require_org()
    try:
        fn(org, task_id, *args, **kw)
    except ERRORS as exc:
        problem = refuse(exc)
        if problem.status_code == 404:
            raise problem from None
        return _go(f"/activity/{task_id}", error=problem.detail)
    orchestrator.handle_events()
    orchestrator.dispatch(org)
    return _go(f"/activity/{task_id}", msg)


@router.post(f"{ROOT}/activity/{{task_id}}/retry")
def retry(task_id: int, note: str = Form("", max_length=3000), user=Depends(require_manager)):
    return _act(task_id, "retried", task_instances.retry, user=user, note=note)


@router.post(f"{ROOT}/activity/{{task_id}}/resolve")
def resolve(task_id: int, note: str = Form("", max_length=3000), user=Depends(require_manager)):
    return _act(task_id, "resolved", task_instances.resolve, user=user, note=note)


@router.post(f"{ROOT}/activity/{{task_id}}/reassign")
def reassign(task_id: int, agent_key: str = Form("", max_length=60),
             reason: str = Form("", max_length=500), user=Depends(require_manager)):
    return _act(task_id, "reassigned", task_instances.reassign, agent_key, user=user, reason=reason)


@router.post(f"{ROOT}/activity/{{task_id}}/cancel")
def cancel(task_id: int, reason: str = Form("", max_length=500), user=Depends(require_manager)):
    return _act(task_id, "cancelled", task_instances.cancel, user=user, reason=reason or "Cancelled.")


@router.get(f"{ROOT}/documents/{{document_id}}", response_class=HTML)
def document(document_id: int, user=Depends(require_viewer), msg: str = ""):
    row = one("SELECT * FROM agent_artifacts WHERE id = %s AND org_id = %s", (document_id, require_org()))
    if row is None:
        raise HTTPException(404, "There is no such document.")
    if not service.can_read(user, row["classification"]):
        raise HTTPException(403, "Managers and above can read this document.")
    review = ""
    if row["review"] == "needs_human_review" and _can(user, "manager"):
        review = f"""<div class=card><form method=post action="{ROOT}/documents/{document_id}/review" class=row>
<button class=ok name=verdict value=approved>I have reviewed this</button>
<button class=bad name=verdict value=rejected>Do not use this</button></form>
<p class=muted>This records your review. It does not send, publish, sign or file anything.</p></div>"""
    return w.page(row["title"], "activity", f"""<div class=card>{w.facts([
        ("Kind", esc(w.label(row["kind"]))), ("Written by", esc(w.label(row["agent_key"]))),
        ("Review", w.pill(row["review"])), ("When", w.when(row["created_at"])),
        ("Task", f'<a href="{ROOT}/activity/{row["task_id"]}">#{row["task_id"]}</a>')])}</div>{review}
<div class=card><div class=prose>{esc(row["body"])}</div></div>""", msg=msg)


@router.post(f"{ROOT}/documents/{{document_id}}/review")
def review_document(document_id: int, verdict: str = Form(...), user=Depends(require_manager)):
    if verdict not in ("approved", "rejected"):
        raise HTTPException(400, "Choose one of the two.")
    row = one("""UPDATE agent_artifacts SET review = %s, reviewed_by = %s, reviewed_at = now()
                 WHERE id = %s AND org_id = %s AND review = 'needs_human_review' RETURNING id""",
              (verdict, user["id"], document_id, require_org()))
    if row is None:
        raise HTTPException(409, "This document is not waiting for a review.")
    audit("agent_document_" + verdict, f"document #{document_id}", user=user)
    return _go(f"/documents/{document_id}", "reviewed")


# ----------------------------------------------------------------------------- 5. projects and tasks

@router.get(f"{ROOT}/projects", response_class=HTML)
def projects(user=Depends(require_viewer), key: str = "", status: str = "",
             page: int = Query(1, ge=1, le=10_000), msg: str = "", error: str = ""):
    org = require_org()
    rows = workflows.recent(org, key=key, status=status, limit=26, offset=(page - 1) * 25)
    more, rows = len(rows) > 25, rows[:25]
    names = [("", "Any workflow"), *[(f.key, f.name) for f in workflows.WORKFLOWS.values()]]
    states = [("", "Any status"), *[(s, w.label(s).capitalize()) for s in (
        "running", "completed", "partially_completed", "failed", "cancelled", "needs_human")]]
    listing = w.table(["Workflow", "Status", "Steps ended", "Started by", "Started"], [
        [f'<a href="{ROOT}/activity/{r["root_task_id"]}">{esc(workflows.WORKFLOWS[r["workflow_key"]].name if r["workflow_key"] in workflows.WORKFLOWS else r["workflow_key"])}</a>',
         w.pill(r["status"]), f"{r['ended']} of {r['steps']}", esc(r["trigger_kind"]),
         w.when(r["started_at"])] for r in rows], "No workflow has run.")
    nav = "".join(f'<a class="btn ghost" href="{ROOT}/projects?key={esc(key)}&status={esc(status)}&page={n}">{t}</a>'
                  for n, t, on in ((page - 1, "Previous", page > 1), (page + 1, "Next", more)) if on)
    cards = "".join(_flow_card(f, user) for f in workflows.WORKFLOWS.values())
    return w.page("Projects and tasks", "projects", _off() + w.filters(
        f"{ROOT}/projects", w.select("key", "Workflow", names, key),
        w.select("status", "Status", states, status)) + f"""<div class=card>{listing}<p class=row>{nav}</p></div>
<p class=muted>Tasks that people own are on the <a href="/admin/tasks">task board</a>.</p>
<h2>Start a workflow</h2><div class=two>{cards}</div>""", msg=msg, error=error)


def _flow_card(flow: workflows.Workflow, user: dict) -> str:
    when = "On request"
    if flow.schedule:
        every, day, hour = flow.schedule
        days = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
        when = f"{'Every day' if every == 'daily' else 'Every ' + days[day]} at {hour:02}:00 UTC, when " \
               "schedules are on"
    steps = "".join(f"<li>{esc(s.title)} <span class=muted>{esc(w.label(s.agent))}"
                    f"{', code' if s.handler else ''}</span></li>" for s in flow.steps)
    fields = "".join(f'<div class=field><label for="{flow.key}-{name}">{esc(about)}</label>'
                     f'<input id="{flow.key}-{name}" name="{name}" maxlength=2000'
                     f'{" required" if name in flow.required else ""}></div>'
                     for name, about in flow.inputs.items())
    act = f'<form method=post action="{ROOT}/workflows/{flow.key}">{fields}<button>Start</button></form>' \
        if _can(user, "editor") else ""
    gates = f'<p class=muted>People decide: {esc("; ".join(flow.gates))}</p>' if flow.gates else ""
    return f"""<div class=card><h3>{esc(flow.name)}</h3><p>{esc(flow.purpose)}</p>
<p class=muted>{esc(when)}</p>{gates}<details><summary>{len(flow.steps)} step{"" if len(flow.steps) == 1 else "s"}</summary><ol>{steps}</ol></details>
<details><summary>Start it</summary>{act or "<p class=muted>Editors and above can start it.</p>"}</details></div>"""


@router.post(f"{ROOT}/workflows/{{key}}")
async def start_workflow(key: str, request: Request, user=Depends(require_editor)):
    form = {str(k): str(v)[:2000].strip() for k, v in (await request.form()).items()}
    try:
        row, created = service.start(require_org(), user, key, form)
    except ERRORS as exc:
        return _go("/projects", error=refuse(exc).detail)
    return _go(f"/activity/{row['root_task_id']}", "started" if created else "exists")


# ----------------------------------------------------------------------------- 2. agents

_LIMITS = {"usd": "US dollars a run", "daily_usd": "US dollars a day", "steps": "Model turns a run",
           "tool_calls": "Tool calls a run", "concurrency": "Running at once",
           "output_tokens": "Output tokens a turn", "timeout_seconds": "Seconds a model call"}


@router.get(f"{ROOT}/agents", response_class=HTML)
def workforce(user=Depends(require_viewer), department: str = "", status: str = "",
              search: str = Query("", max_length=100)):
    rows = registry.listing(require_org(), department=department, status=status, search=search)
    states = [("", "Any status"), ("active", "Active"), ("paused", "Paused"), ("retired", "Retired")]
    listing = w.table(["Agent", "Department", "Status", "Autonomy", "Open instances", "Last used"], [
        [f'<a href="{ROOT}/agents/{esc(r["agent_key"])}">{esc(r["name"])}</a><div class=muted>'
         f'{esc(r["mission"])}</div>', esc(definitions.DEPARTMENTS.get(r["department"], r["department"])),
         w.pill(r["status"]), str(r["autonomy"]),
         f'<a href="{ROOT}/activity?agent={esc(r["agent_key"])}&state=open">{r["open_instances"]}</a>'
         f' <span class=muted>{r["running"]} running</span>', w.when(r["last_used_at"])] for r in rows],
        "No agents match.", numbers=(3,))
    return w.page("Agents", "agents", w.filters(
        f"{ROOT}/agents", w.text("search", "Name or purpose", search, limit=100),
        w.select("department", "Department", w.departments(), department),
        w.select("status", "Status", states, status)) + f"""<div class=card>
<p class=muted>{len(rows)} definitions. A definition is a role. Each task gets its own new instance of one.</p>
{listing}</div>""")


@router.get(f"{ROOT}/agents/{{key}}", response_class=HTML)
def agent_page(key: str, user=Depends(require_viewer), msg: str = "", error: str = ""):
    org = require_org()
    row = registry.get(org, key)
    if row is None:
        raise HTTPException(404, "There is no such agent.")
    conf, policy = row["config"], row["config"]["model_policy"]
    rows, total = service.tasks(org, agent=key, size=10)
    tools = w.table(["Tool", "Changes something", "Connection"], [
        [f"<code>{esc(k)}</code><div class=muted>{esc(t.purpose)}</div>",
         "needs approval" if t.mutates and t.external else "inside Growth OS" if t.mutates else "no",
         w.pill(tool_registry.status(t))] for k in conf["tools"] if (t := tool_registry.get(k))], "")
    prompt = registry.prompt_for(row["id"], row["version"])
    newer = "<div class=warnbox>A newer version of this agent shipped with the code. Your changes are " \
            "kept.</div>" if registry.newer_shipped(row) else ""
    history = w.table(["Version", "Note", "By", "When"], [
        [str(v["version"]), esc(v["note"]), esc(v["author"] or "shipped"), w.when(v["created_at"])]
        for v in registry.versions(row["id"])], "")
    edit = ""
    if _can(user, "owner"):
        boxes = "".join(
            f'<label class=chk><input type=checkbox name=tools value="{esc(k)}"'
            f'{" checked" if k in conf["tools"] else ""}>{esc(k)}</label>' for k in tool_registry.all_tools())
        nums = "".join(w.text(f"limit_{k}", _LIMITS.get(k, w.label(k).capitalize()), str(v), limit=12)
                       for k, v in conf["limits"].items())
        edit = f"""<h2>Change this agent</h2><div class=card>
<form method=post action="{ROOT}/agents/{esc(key)}"><input type=hidden name=expected_version value={row["version"]}>
<div class=grid>{w.select("status", "Status", [(s, s.capitalize()) for s in ("active", "paused", "retired")], row["status"])}
{w.select("autonomy", "Autonomy", [(str(n), t) for n, t in enumerate((
    "0: read only", "1: internal drafts and notes", "2: may ask for outside changes",
    "3: may make low-risk outside changes"))], str(row["autonomy"]))}
{w.select("tier", "Model tier", [(t, t.replace("_", " ").capitalize()) for t in config.TIERS], policy["tier"])}</div>
<h3>Limits</h3><div class=grid>{nums}</div><h3>Tools</h3><div>{boxes}</div>
{w.text("system_prompt", "Instructions", prompt, rows=16, limit=12000)}
{w.text("note", "Why you are changing this", required=True, limit=500)}<button>Save as a new version</button></form></div>"""
    return w.page(row["name"], "agents", f"""{newer}<div class=card>{w.facts([
        ("Purpose", esc(row["mission"])), ("Department", esc(definitions.DEPARTMENTS[row["department"]])),
        ("Status", w.pill(row["status"])), ("Version", f"{row['version']}"
         + (", changed here" if row["customised"] else ", as shipped")),
        ("Takes tasks of type", esc(", ".join(w.label(t) for t in conf["task_types"]))),
        ("Needs", esc("; ".join(conf["required_context"]))), ("Done when", esc("; ".join(conf["success_criteria"]))),
        ("Hands over when", esc("; ".join(conf["escalation"]))),
        ("Reviewed by another agent", "always" if conf["independent_review"] else "for high-risk tasks"),
        ("Model", esc(f"{policy['tier']} tier; {', then '.join(policy['providers'])}"))])}</div>
<h2>Recent instances</h2><div class=card>{w.task_rows(rows)}<p class=muted><a href="{ROOT}/activity?agent={esc(key)}">All {total}</a></p></div>
<h2>Tools it may use</h2><div class=card>{tools}</div>
{"<h2>Instructions</h2><details class=card><summary>Read the instructions</summary><div class=prose>" + esc(prompt) + "</div></details>" if _can(user, "admin") else ""}
{edit}<h2>Versions</h2><div class=card>{history}</div>""", msg=msg, error=error)


@router.post(f"{ROOT}/agents/{{key}}")
async def save_agent(key: str, request: Request, user=Depends(require_owner)):
    form = await request.form()
    org = require_org()
    row = registry.get(org, key)
    if row is None:
        raise HTTPException(404, "There is no such agent.")
    conf = row["config"]
    try:
        limits = {k: (float if k in ("usd", "daily_usd") else int)(str(form.get(f"limit_{k}", v)))
                  for k, v in conf["limits"].items()}
        wanted = {"status": str(form.get("status", row["status"])),
                  "autonomy": int(str(form.get("autonomy", row["autonomy"]))),
                  "tier": str(form.get("tier", conf["model_policy"]["tier"])),
                  "tools": sorted({str(t) for t in form.getlist("tools")}), "limits": limits,
                  "system_prompt": str(form.get("system_prompt", "")).replace("\r\n", "\n").strip()}
        now = {"status": row["status"], "autonomy": row["autonomy"], "tier": conf["model_policy"]["tier"],
               "tools": sorted(conf["tools"]), "limits": conf["limits"],
               "system_prompt": registry.prompt_for(row["id"], row["version"]).strip()}
        changes = {k: v for k, v in wanted.items() if v != now[k]}
        if not changes:
            return _go(f"/agents/{key}", error="Nothing was changed.")
        registry.update(org, key, user, {**changes, "note": str(form.get("note", ""))[:500]},
                        expected_version=int(str(form.get("expected_version", 0))))
    except ValueError as exc:
        return _go(f"/agents/{key}", error=str(exc))
    return _go(f"/agents/{key}", "saved")


# ----------------------------------------------------------------------------- 4 and 7-11. departments

def _department(org: int, keys: tuple[str, ...], flows: tuple[str, ...], user: dict) -> str:
    """What every department page shows: its open work, its documents and its workflows."""
    rows = q("""SELECT a.task_id, t.title, a.state, a.state_reason, a.execution_mode, a.updated_at,
                       i.agent_key, i.instance_key, i.assignment_reason, d.name AS agent_name, d.department
                FROM agent_tasks a JOIN tasks t ON t.id = a.task_id
                JOIN agent_instances i ON i.task_id = a.task_id AND i.is_current
                JOIN agent_definitions d ON d.id = i.definition_id
                WHERE a.org_id = %s AND d.department = ANY(%s)
                ORDER BY a.finished_at IS NULL DESC, a.updated_at DESC LIMIT 15""", (org, list(keys)))
    docs = [d for d in q("""SELECT x.id, x.title, x.kind, x.review, x.classification, x.created_at
                            FROM agent_artifacts x JOIN agent_definitions d ON d.org_id = x.org_id
                              AND d.agent_key = x.agent_key
                            WHERE x.org_id = %s AND d.department = ANY(%s) ORDER BY x.id DESC LIMIT 30""",
                         (org, list(keys))) if service.can_read(user, d["classification"])][:10]
    docs_table = w.table(["Document", "Kind", "Review", "When"], [
        [f'<a href="{ROOT}/documents/{d["id"]}">{esc(d["title"])}</a>', esc(w.label(d["kind"])),
         w.pill(d["review"]), w.when(d["created_at"])] for d in docs], "No documents yet.")
    cards = "".join(_flow_card(workflows.WORKFLOWS[k], user) for k in flows)
    return f"""<h2>Agent work</h2><div class=card>{w.task_rows(rows)}</div>
<h2>Documents</h2><div class=card>{docs_table}</div>
{f"<h2>Workflows</h2><div class=two>{cards}</div>" if cards else ""}"""


@router.get(f"{ROOT}/departments", response_class=HTML)
def departments(user=Depends(require_viewer)):
    org = require_org()
    rows = {r["department"]: r for r in q("""
        SELECT d.department, count(DISTINCT d.id) AS agents,
               count(a.task_id) FILTER (WHERE a.finished_at IS NULL AND a.state <> 'needs_human') AS open,
               count(a.task_id) FILTER (WHERE a.state = 'needs_human') AS needs,
               count(a.task_id) FILTER (WHERE a.state = 'completed'
                                        AND a.finished_at > now() - interval '30 days') AS done,
               COALESCE(sum(a.spent_usd) FILTER (WHERE a.created_at > now() - interval '30 days'
                                                 AND a.execution_mode <> 'rollup'), 0) AS spent
        FROM agent_definitions d LEFT JOIN agent_instances i ON i.definition_id = d.id AND i.is_current
        LEFT JOIN agent_tasks a ON a.task_id = i.task_id WHERE d.org_id = %s GROUP BY d.department""",
                                       (org,))}
    listing = w.table(["Department", "Agents", "Open", "Need a person", "Completed in 30 days",
                       "Spent in 30 days"], [
        [f'<a href="{ROOT}/departments/{k}">{esc(name)}</a>', str(r["agents"]), str(r["open"]),
         str(r["needs"]), str(r["done"]), w.money(r["spent"])]
        for k, name in definitions.DEPARTMENTS.items() if (r := rows.get(k))], "No agents are set up yet.",
        numbers=(1, 2, 3, 4, 5))
    return w.page("Departments", "departments", f"<div class=card>{listing}</div>")


@router.get(f"{ROOT}/departments/{{key}}", response_class=HTML)
def department_page(key: str, user=Depends(require_viewer)):
    if key not in definitions.DEPARTMENTS:
        raise HTTPException(404, "There is no such department.")
    org = require_org()
    owned = {a.key for a in definitions.AGENTS if a.department == key}
    flows = tuple(f.key for f in workflows.WORKFLOWS.values() if f.owner in owned)
    agents = w.table(["Agent", "Status", "Open instances"], [
        [f'<a href="{ROOT}/agents/{esc(r["agent_key"])}">{esc(r["name"])}</a><div class=muted>'
         f'{esc(r["mission"])}</div>', w.pill(r["status"]), str(r["open_instances"])]
        for r in registry.listing(org, department=key)], "No agents.")
    return w.page(definitions.DEPARTMENTS[key], "departments",
                  f"<div class=card>{agents}</div>{_department(org, (key,), flows, user)}")


def _reading(title: str, found: dict, note: str = "") -> str:
    """A reading from the SaaS, or the reason there is none."""
    gaps = "".join(f"<div class=warnbox>{esc(g)}</div>" for g in found["gaps"])
    if found["data"] is None:
        return f"<div class=card><h3>{esc(title)}</h3><p>Not available.</p>{gaps}</div>"
    data = found["data"]
    parts = []
    simple = [(w.label(k).capitalize(), esc(v if v is not None else "not available"))
              for k, v in data.items() if not isinstance(v, (list, dict))]
    parts.append(w.facts(simple) if simple else "")
    for k, v in data.items():
        if isinstance(v, list) and v and isinstance(v[0], dict):
            heads = list(v[0])
            parts.append(f"<h4>{esc(w.label(k).capitalize())}</h4>" + w.table(
                [w.label(h).capitalize() for h in heads],
                [[esc("" if r.get(h) is None else r.get(h)) for h in heads] for r in v[:20]], ""))
        elif isinstance(v, dict) and v:
            parts.append(f"<h4>{esc(w.label(k).capitalize())}</h4>" + w.facts(
                [(w.label(a), esc(b)) for a, b in v.items()]))
        elif isinstance(v, list):
            parts.append(f"<p class=muted>{esc(w.label(k).capitalize())}: none</p>")
    return f"<div class=card><h3>{esc(title)}</h3>{''.join(parts)}{gaps}" \
           f"<p class=muted>Read {w.when(found['as_of'])}. {esc(note)}</p></div>"


@router.get(f"{ROOT}/saas", response_class=HTML)
def saas_page(user=Depends(require_viewer)):
    org = require_org()
    panels = _reading("Product health", service.saas("/platform/health"))
    if _can(user, "manager"):
        panels += (_reading("Exchange connections", service.saas("/connections/summary"), "Counts only.")
                   + _reading("Strategy deployments", service.saas("/deployments/summary", hours=24),
                              "Last 24 hours.")
                   + _reading("Risk rules", service.saas("/risk/summary", hours=24), "Last 24 hours."))
    else:
        panels += "<div class=card>Managers and above see connections, deployments and risk.</div>"
    cursor = one("SELECT last_ok_at, last_error FROM agent_feed_cursors WHERE name = %s", (feed.NAME,))
    line = f"Last read {w.when(cursor['last_ok_at'])}. " + (f"Error: {esc(w.label(cursor['last_error']))}."
                                                            if cursor["last_error"] else "No error.") \
        if cursor else "The event feed has not been read yet."
    return w.page("SaaS operations", "saas", f"""<p class=muted>Read-only. Nothing on this page, and no
agent, can change accounts, strategies, limits or orders.</p><div class=two>{panels}</div>
<div class=card><h3>Event feed</h3><p>{line}</p></div>
{_department(org, ("trading_operations", "devops"), ("trading_incident",), user)}""")


@router.get(f"{ROOT}/engineering", response_class=HTML)
def engineering_page(user=Depends(require_viewer), msg: str = ""):
    org = require_org()
    health = ops.health()
    jobs = ", ".join(f"{n} {s}" for s, n in health["jobs"].items()) or "none"
    names = {"anthropic": "Anthropic Claude", "xai": "xAI Grok"}
    circuits = w.table(["Provider", "State", "Last success", "Last error"], [
        [esc(names[p]), w.pill("not_configured" if not providers.get(p).configured() else
                            "failing" if h["open"] else "available"), w.when(h.get("last_ok_at")),
         esc(w.label(h.get("last_error") or "none"))]
        for p in names if (h := model_router.health(p))], "")
    found = ""
    if _can(user, "manager"):
        rows = w.table(["Finding", "Severity", "Recommended change", "Task"], [
            [esc(f["title"]), w.pill(f["severity"]), esc(f["fix"]),
             f'<a href="{ROOT}/activity/{f["task_id"]}">{w.pill(f["task_state"])}</a>' if f["task_id"]
             else "not tracked"] for f in observability.security_findings(org)], "No open findings.")
        button = f'<form method=post action="{ROOT}/findings"><button class=ghost>Track every finding as ' \
                 "a task</button></form>" if _can(user, "admin") else ""
        found = f"<h2>Open security findings</h2><div class=card>{rows}{button}</div>"
    return w.page("Engineering", "engineering", f"""<div class=two><div class=card><h3>Growth OS</h3>{w.facts([
        ("Jobs", esc(jobs)), ("Stuck jobs", str(health["stuck_jobs"])),
        ("Workers seen", str(len(health["workers"])))])}<p class=muted><a href="/admin/jobs">Background jobs</a></p></div>
<div class=card><h3>Model providers</h3>{circuits}</div></div>{found}
{_department(org, ("engineering", "qa", "product", "security"),
             ("customer_defect", "feature_request", "bug_triage", "security_incident", "docs_update"), user)}""",
                  msg=msg)


@router.post(f"{ROOT}/findings")
def track(user=Depends(require_admin)):
    try:
        observability.track_findings(require_org(), user)
    except ERRORS as exc:
        return _go("/engineering", error=refuse(exc).detail)
    return _go("/engineering", "tracked")


@router.get(f"{ROOT}/customers", response_class=HTML)
def customers_page(user=Depends(require_viewer)):
    org = require_org()
    panels = ""
    if _can(user, "manager"):
        panels = '<div class=two>' + _reading("Support tickets", service.saas(
            "/support/tickets", status="open", limit=20), "Open tickets.") + _reading(
            "Activation", service.saas("/activation/summary", hours=720), "Last 30 days.") + "</div>"
    return w.page("Customer operations", "customers", panels + _department(
        org, ("support", "customer_success", "sales"),
        ("customer_defect", "onboarding_review", "churn_review", "partnership", "partner_leads"), user))


@router.get(f"{ROOT}/marketing", response_class=HTML)
def marketing_page(user=Depends(require_viewer)):
    org = require_org()
    rows = [m for m in metrics.company(org, 7) if m["key"].startswith(("posts_", "search_"))]
    return w.page("Marketing", "marketing", f"""<div class=card>{w.metrics_table(rows)}
<p class=muted><a href="/admin/pipeline/review">Review posts</a>, <a href="/admin/crypto-news">Crypto news</a>,
<a href="/admin/pipeline/results">Results</a></p></div>
{_department(org, ("marketing",), ("crypto_news_campaign", "seo_audit"), user)}""")


@router.get(f"{ROOT}/finance", response_class=HTML)
def finance_page(user=Depends(require_viewer)):
    if not _can(user, "manager"):
        return w.page("Finance", "finance",
                      "<div class=empty>Finance figures are visible to managers and above.</div>")
    from ...orgs import DEFAULT_ORG_ID

    org = require_org()
    if org != DEFAULT_ORG_ID:
        return w.page("Finance", "finance",
                      "<div class=empty>The ledger belongs to the home organisation.</div>")
    book = finance.ledger(30)
    pay = w.table(["Currency", "Payments", "Total", "Refunded"], [
        [esc(p["currency"].strip()), str(p["payments"]), f"{p['gross_minor'] / 100:,.2f}",
         f"{(p['refunded_minor'] or 0) / 100:,.2f}"] for p in book["payments"]],
        "No payment was recorded in the last 30 days.", numbers=(1, 2, 3))
    gaps = q("""SELECT measure, saas_value, growth_value, range_start, range_end FROM
                reconciliation_divergences WHERE resolved_at IS NULL ORDER BY id DESC LIMIT 20""")
    diff = w.table(["Measure", "SaaS", "Ledger", "Period"], [
        [esc(w.label(g["measure"])), esc(g["saas_value"]), esc(g["growth_value"]),
         f"{esc(g['range_start'])} to {esc(g['range_end'])}"] for g in gaps], "No open difference is recorded.")
    link = "connected" if finance.gateway_connected() else "not connected"
    return w.page("Finance", "finance", f"""<p class=muted>Read-only. Refunds, payouts and corrections are
made by people in <a href="/admin/payouts">Payouts</a> or the payment provider. Razorpay is {link}.</p>
<div class=two><div class=card><h3>Payments, last 30 days</h3>{pay}<p class=muted>From the payments ledger.</p></div>
{_reading("Subscriptions", service.saas("/subscriptions/summary"))}
{_reading("Payment events", service.saas("/payments/events", hours=72), "Last 72 hours.")}</div>
<h2>Open differences</h2><div class=card>{diff}</div>
{_department(org, ("finance", "legal"), ("payment_discrepancy", "weekly_finance"), user)}""")


# ----------------------------------------------------------------------------- 12. intelligence

@router.get(f"{ROOT}/intelligence", response_class=HTML)
def intelligence(user=Depends(require_viewer), days: int = Query(30, ge=1, le=365)):
    org = require_org()
    perf = observability.performance(org, days)
    t, d = perf["tasks"], perf["decisions"]

    def share(value: float | None, of: int) -> str:
        return "not available" if value is None else f"{value:.0%} of {of}"

    ended = t["completed"] + t["partial"] + t["failed"]
    cards = (w.kpi("Tasks completed", str(t["completed"]), share(perf["completion_rate"], ended) + " ended")
             + w.kpi("Passed their check", share(perf["verification_pass_rate"], perf["verifications"]),
                     "checks")
             + w.kpi("Median time to complete", "not available" if t["median_seconds"] is None else
                     f"{t['median_seconds'] / 60:.1f} min")
             + w.kpi("Repeat attempts", str(perf["runs"]["retries"]), f"of {perf['runs']['total']} runs")
             + w.kpi("Approvals", f"{d['approved']} approved",
                     f"{d['rejected']} rejected, {d['expired']} expired"))
    agents = w.table(["Agent", "Tasks", "Completed", "Failed", "Spent"], [
        [f'<a href="{ROOT}/agents/{esc(a["agent_key"])}">{esc(w.label(a["agent_key"]))}</a>', str(a["tasks"]),
         str(a["completed"]), str(a["failed"]), w.money(a["spent_usd"])] for a in perf["agents"]],
        "No agent has worked in this period.", numbers=(1, 2, 3, 4))
    tools = w.table(["Tool", "Calls", "Succeeded", "Refused", "Failed", "Average time"], [
        [f"<code>{esc(x['tool_key'])}</code>", str(x["calls"]), str(x["ok"]), str(x["denied"]),
         str(x["failed"]), f"{x['latency_ms']} ms" if x["latency_ms"] is not None else "not available"]
        for x in perf["tools"]], "No tool was used.", numbers=(1, 2, 3, 4, 5))
    private = ""
    if _can(user, "manager"):
        spend = observability.usage(org, days)
        models = w.table(["Model", "Calls", "Failed", "Tokens in", "From cache", "Tokens out", "Cost",
                          "Basis"], [
            [esc(f"{m['provider']} {m['model']}"), str(m["calls"]), str(m["failed"]),
             f"{m['input_tokens'] or 0:,}", f"{m['cached_tokens'] or 0:,}", f"{m['output_tokens'] or 0:,}",
             w.money(m["cost_usd"]), esc(w.label(m["cost_basis"]))] for m in spend["by_model"]],
            "No model was called.", numbers=(1, 2, 3, 4, 5, 6))
        private = f"""<h2>Model spend</h2><div class=card><p>Today ${spend["today_usd"]:.2f} of
${spend["daily_budget_usd"]}. This month ${spend["month_usd"]:.2f} of ${spend["monthly_budget_usd"]}.</p>{models}
<p class=muted>{esc(spend["note"])}</p></div>
<h2>Company figures</h2><div class=card>{w.metrics_table(metrics.company(org, min(days, 90)))}</div>"""
    windows = [("7", "7 days"), ("30", "30 days"), ("90", "90 days"), ("365", "One year")]
    return w.page("Company intelligence", "intelligence", w.filters(
        f"{ROOT}/intelligence", w.select("days", "Period", windows, str(days))) + f"""
<div class=grid>{cards}</div>{private}<h2>Agents</h2><div class=card>{agents}</div>
<h2>Tools</h2><div class=card>{tools}</div>
{_department(org, ("data", "executive"), ("daily_briefing", "weekly_report", "agent_quality"), user)}""")


# ----------------------------------------------------------------------------- 13. knowledge

@router.get(f"{ROOT}/knowledge", response_class=HTML)
def knowledge_page(user=Depends(require_viewer), status: str = "", search: str = Query("", max_length=200),
                   page: int = Query(1, ge=1, le=10_000), msg: str = "", error: str = ""):
    org = require_org()
    rows = [m for m in memory.listing(org, status=status, search_text=search, limit=51,
                                      offset=(page - 1) * 50)]
    more = len(rows) > 50
    cards = ""
    for m in rows[:50]:
        if not service.can_read(user, m["classification"]):
            continue
        act = f"""<form method=post action="{ROOT}/knowledge/{m["id"]}" class=row>
<select name=fact_type aria-label="Accept as" style="width:auto">{"".join(f'<option value="{k}"{" selected" if k == m["fact_type"] else ""}>{esc(w.label(k).capitalize())}</option>' for k in memory.FACT_TYPES)}</select>
<button class=ok name=accept value=yes>Accept</button><button class=bad name=accept value=no>Reject</button></form>""" \
            if m["status"] == "proposed" and _can(user, "admin") else ""
        cards += f"""<div class=card><div class=row>{w.pill(m["status"])}{w.pill(m["fact_type"])}
<span class=muted>{esc(m["namespace"])}</span></div><h3>{esc(m["title"])}</h3><div class=prose>{esc(m["body"])}</div>
<p class=muted>Source: {esc(w.label(m["source_kind"]))} {esc(m["source_ref"])}. {
    f"Reviewed by {esc(m['reviewer'])}" if m["reviewer"] else "Not reviewed"}. {
    f"Expires {w.when(m['expires_at'])}" if m["expires_at"] else "Does not expire"}.</p>{act}</div>"""
    states = [("", "Any status"), *[(s, s.capitalize()) for s in ("proposed", "active", "rejected",
                                                                  "superseded")]]
    add = f"""<h2>Add a company policy or fact</h2><div class=card><form method=post action="{ROOT}/knowledge/new">
{w.text("title", "Title", required=True, limit=200)}{w.text("body", "What every agent should know", rows=5, required=True, limit=8000)}
{w.select("fact_type", "Kind", [("human_policy", "Policy"), ("verified_fact", "Verified fact")])}
<button>Add</button></form></div>""" if _can(user, "admin") else ""
    nav = "".join(f'<a class="btn ghost" href="{ROOT}/knowledge?status={esc(status)}&search={quote(search)}&page={n}">{t}</a>'
                  for n, t, on in ((page - 1, "Previous", page > 1), (page + 1, "Next", more)) if on)
    return w.page("Knowledge", "knowledge", """<p class=muted>What agents propose waits here until a person
accepts it. Brand rules and product facts are in <a href="/admin/knowledge">Brand knowledge</a>.</p>""" + w.filters(
        f"{ROOT}/knowledge", w.text("search", "Words", search, limit=200),
        w.select("status", "Status", states, status))
        + (cards or "<div class=empty>Nothing is stored yet.</div>") + f"<p class=row>{nav}</p>{add}",
        msg=msg, error=error)


@router.post(f"{ROOT}/knowledge/new")
def add_knowledge(title: str = Form(..., min_length=3, max_length=200),
                  body: str = Form(..., min_length=10, max_length=8000),
                  fact_type: str = Form("human_policy"), user=Depends(require_admin)):
    if fact_type not in ("human_policy", "verified_fact"):
        raise HTTPException(400, "Choose a policy or a verified fact.")
    memory.add_by_person(org_id=require_org(), user=user, namespace="company", title=title, body=body,
                         fact_type=fact_type)
    return _go("/knowledge", "memory")


@router.post(f"{ROOT}/knowledge/{{item_id}}")
def review_knowledge(item_id: int, accept: str = Form(...), fact_type: str = Form(""),
                     user=Depends(require_admin)):
    try:
        row = memory.review(item_id, require_org(), user, accept=accept == "yes",
                            fact_type=fact_type or None)
    except ValueError as exc:
        return _go("/knowledge", error=str(exc))
    if row is None:
        return _go("/knowledge", error="That item is not waiting for a review.")
    return _go("/knowledge", "memory")


# ----------------------------------------------------------------------------- 14. configuration

@router.get(f"{ROOT}/configuration", response_class=HTML)
def configuration(user=Depends(require_viewer), msg: str = "", error: str = ""):
    if not _can(user, "admin"):
        return w.page("Configuration", "configuration",
                      "<div class=empty>Admins and above see configuration.</div>")
    org = require_org()
    flags = w.table(["Setting", "Now"], [
        [f"<code>{esc(k)}</code>", "on" if config.flag(k) else "off"] for k in config.FLAGS]
        + [[f"<code>{esc(k)}</code>", str(config.integer(k))] for k in config.INTS]
        + [[f"<code>{esc(k)}</code>", f"${config.money(k)}"] for k in config.MONEY]
        + [[f"<code>{esc(k)}</code>", esc(config.model_for(k.split("_")[0].lower(),
                                                         k.split("_")[2].lower()))]
           for k in config.MODELS], "")
    on = policy_engine.switches(org)
    switches = w.table(["Stops", "State", "Why", "Changed by", ""], [
        [f"{esc(w.label(s['scope']))} <code>{esc(s['target'])}</code>",
         w.pill("stopped" if s["active"] else "released"), esc(s["reason"]),
         f"{esc(s['changed_by_name'] or 'unknown')}, {w.when(s['changed_at'])}",
         _switch_form(s["scope"], s["target"], False, "Release") if s["active"] else ""] for s in on],
        "Nothing is stopped.")
    targets = [*[(f"department:{k}", f"Department: {n}") for k, n in definitions.DEPARTMENTS.items()],
               *[(f"agent:{a.key}", f"Agent: {a.name}") for a in definitions.AGENTS],
               *[(f"workflow:{f.key}", f"Workflow: {f.name}") for f in workflows.WORKFLOWS.values()],
               *[(f"tool:{k}", f"Tool: {k}") for k in tool_registry.all_tools()],
               ("provider:anthropic", "Provider: Anthropic"), ("provider:xai", "Provider: xAI")]
    tools = w.table(["Tool", "Kind", "Approval", "Data", "Connection"], [
        [f"<code>{esc(t.key)}</code><div class=muted>{esc(t.purpose)}</div>",
         "changes outside" if t.mutates and t.external else "changes inside" if t.mutates else "reads",
         "every time" if t.approval == "always" else "outside changes" if t.mutates and t.external else "none",
         esc(w.label(t.data_class)),
         w.pill(tool_registry.status(t)) + (f"<div class=muted>needs {esc(', '.join(m))}</div>"
                                            if (m := tool_registry.missing_config(t)) else "")]
        for t in tool_registry.all_tools().values()], "")
    problems = "".join(f"<li>{esc(p)}</li>" for p in config.problems())
    problems = f"<div class=warnbox><ul>{problems}</ul></div>" if problems else ""
    return w.page("Configuration", "configuration", f"""{problems}<h2>Stop work</h2><div class=two>
<div class=card><h3>Stop all agents</h3><p>No agent starts or continues until you release it.</p>{_switch_form("all", "*", True, "Stop all agents", "bad")}</div>
<div class=card><h3>Emergency mode</h3><p>Agents keep reading and reporting, and cannot change anything outside.</p>{_switch_form("emergency", "*", True, "Turn on emergency mode", "bad")}</div>
<div class=card><h3>Stop one thing</h3><form method=post action="{ROOT}/switches"><input type=hidden name=active value=yes>
{w.select("what", "What", targets)}{w.text("reason", "Why", required=True, limit=500)}<button class=bad>Stop it</button></form></div></div>
<h2>Switches</h2><div class=card>{switches}</div>
<h2>Agents</h2><div class=card><p>Instructions, tools, autonomy and limits are changed on each <a href="{ROOT}/agents">agent's page</a>,
by an owner. Each change is a new version.</p></div>
<h2>Settings in use</h2><div class=card><p class=muted>Change these in <a href="/admin/pipeline/setup">Setup</a> or the environment.</p>{flags}</div>
<h2>Tools</h2><div class=card>{tools}</div>""", msg=msg, error=error)


def _switch_form(scope: str, target: str, active: bool, button: str, kind: str = "ghost") -> str:
    ident = f"why-{scope}-{target}-{active}".replace("*", "any")
    return f"""<form method=post action="{ROOT}/switches"><input type=hidden name=what value="{esc(scope)}:{esc(target)}">
<input type=hidden name=active value={"yes" if active else "no"}><div class=field><label for="{esc(ident)}">Why</label>
<input id="{esc(ident)}" name=reason required maxlength=500></div><button class={kind}>{esc(button)}</button></form>"""


@router.post(f"{ROOT}/switches")
def set_switch(what: str = Form(..., max_length=120), active: str = Form(...),
               reason: str = Form(..., min_length=3, max_length=500), user=Depends(require_admin)):
    scope, _, target = what.partition(":")
    if scope not in ("all", "emergency", "department", "agent", "tool", "provider", "workflow"):
        raise HTTPException(400, "Choose something to stop.")
    org = require_org()
    policy_engine.set_switch(org, scope, target or "*", active == "yes", user=user, reason=reason)
    if active != "yes":
        orchestrator.dispatch(org)
    return _go("/configuration", "switched")


