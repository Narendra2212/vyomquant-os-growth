"""HTML pieces the company pages share. Everything dynamic goes through `esc`."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from ...ui import admin_page, esc
from .. import definitions

ROOT = "/admin/company"
TABS: tuple[tuple[str, str, str], ...] = (
    ("overview", ROOT, "Overview"), ("console", f"{ROOT}/console", "Console"),
    ("approvals", f"{ROOT}/approvals", "Approvals"), ("activity", f"{ROOT}/activity", "Agent activity"),
    ("projects", f"{ROOT}/projects", "Projects and tasks"), ("agents", f"{ROOT}/agents", "Agents"),
    ("departments", f"{ROOT}/departments", "Departments"), ("saas", f"{ROOT}/saas", "SaaS operations"),
    ("engineering", f"{ROOT}/engineering", "Engineering"),
    ("customers", f"{ROOT}/customers", "Customers"), ("marketing", f"{ROOT}/marketing", "Marketing"),
    ("finance", f"{ROOT}/finance", "Finance"),
    ("intelligence", f"{ROOT}/intelligence", "Intelligence"),
    ("knowledge", f"{ROOT}/knowledge", "Knowledge"),
    ("configuration", f"{ROOT}/configuration", "Configuration"))
STYLE = """<style>
.cotabs{display:flex;flex-wrap:wrap;gap:4px;margin:0 0 18px;padding-bottom:10px;border-bottom:1px solid var(--line)}
.cotabs a{padding:6px 11px;border-radius:8px;color:var(--muted);font-size:14px;white-space:nowrap}
.cotabs a:hover{background:var(--chip);color:var(--text);text-decoration:none}
.cotabs a[aria-current=page]{background:var(--chip);color:var(--text);font-weight:600}
.scroll{overflow-x:auto}.filters{display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin:0 0 14px}
.filters>div{min-width:150px;flex:1}.filters label,.field label{display:block;margin-bottom:4px}.field{margin:10px 0}
.tl{list-style:none;margin:0;padding:0}.tl li{display:grid;grid-template-columns:92px minmax(0,1fr);gap:12px;
 padding:8px 0;border-bottom:1px solid var(--line)}.tl li:last-child{border:0}
pre.code{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--bg);border:1px solid var(--line);
 border-radius:10px;padding:12px;font-size:13px;max-height:420px;overflow:auto;margin:8px 0}
.scroll .pill,.scroll time,.scroll code{white-space:nowrap}.scroll td{overflow-wrap:break-word}.scroll table{min-width:560px}
.prose{white-space:pre-wrap;overflow-wrap:anywhere}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
dl.facts{display:grid;grid-template-columns:minmax(110px,170px) minmax(0,1fr);gap:6px 14px;margin:0}dl.facts dt{color:var(--muted);font-size:13px}
dl.facts dd{margin:0;overflow-wrap:anywhere}summary{cursor:pointer}a:focus-visible,summary:focus-visible,button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.six{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
@media (max-width:640px){.six{grid-template-columns:repeat(2,minmax(0,1fr))}dl.facts{grid-template-columns:96px minmax(0,1fr)}.tl li{grid-template-columns:minmax(0,1fr);gap:2px}.cotabs{flex-wrap:nowrap;overflow-x:auto}}
</style>"""
TONE = {"completed": "ok", "succeeded": "ok", "pass": "ok", "active": "ok", "approved": "ok",
        "executed": "ok", "available": "ok", "ok": "ok", "awaiting_approval": "warn",
        "needs_human": "warn", "partially_completed": "warn", "pending": "warn", "retry_wait": "warn",
        "waiting_approval": "warn", "inconclusive": "warn", "paused": "warn", "medium": "warn",
        "needs_human_review": "warn", "proposed": "warn", "not_configured": "warn", "unknown": "warn",
        "failed": "bad", "expired": "bad", "timed_out": "bad", "fail": "bad", "error": "bad",
        "denied": "bad", "high": "bad", "critical": "bad", "invalidated": "bad"}
EVALUATORS = {"deterministic": "rules in code", "model": "a second agent", "human": "a person"}
MESSAGES = {
    "created": "The task was created.", "exists": "The same request is already open, so it was not "
    "created again.", "started": "The workflow started.", "cancelled": "The task was cancelled.",
    "retried": "A new attempt is queued.", "reassigned": "The task has a new owner.",
    "resolved": "Your result was recorded.", "approved": "Your approval was recorded. The action runs "
    "after one more check.", "rejected": "Your decision was recorded and sent to the agent.",
    "saved": "The change was saved as a new version.", "switched": "The switch was changed.",
    "memory": "The knowledge base was updated.", "reviewed": "The document's review was recorded.",
    "tracked": "Every open finding now has a task."}


def label(text: Any) -> str:
    return str(text or "").replace("_", " ")


def pill(text: Any) -> str:
    return f'<span class="pill {TONE.get(str(text), "")}">{esc(label(text))}</span>'


def when(value: Any) -> str:
    if not value:
        return '<span class=muted>never</span>'
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return f'<time datetime="{esc(value.isoformat())}">{value:%d %b %H:%M}</time>'


def money(value: Any) -> str:
    return "not available" if value is None else f"${float(value):,.4f}"


def page(title: str, tab: str, body: str, *, msg: str = "", error: str = "") -> str:
    tabs = "".join(
        f'<a href="{href}"{" aria-current=page" if key == tab else ""}>{esc(name)}</a>'
        for key, href, name in TABS)
    note = f'<div class=flash role=status>{esc(MESSAGES[msg])}</div>' if msg in MESSAGES else ""
    if error:
        note += f'<div class=badbox role=alert>{esc(error)}</div>'
    active = "company_approvals" if tab == "approvals" else "company"
    return admin_page(title, f'{STYLE}<nav class=cotabs aria-label="AI Company">{tabs}</nav>'
                             f"<h1>{esc(title)}</h1>{note}{body}", active=active)


def table(heads: list[str], rows: list[list[str]], empty: str, *, numbers: tuple[int, ...] = ()) -> str:
    """Cells are HTML the caller has already escaped."""
    if not rows:
        return f"<div class=empty>{esc(empty)}</div>"
    head = "".join(f'<th scope=col{" class=n" if i in numbers else ""}>{esc(h)}</th>'
                   for i, h in enumerate(heads))
    body = "".join("<tr>" + "".join(f'<td{" class=n" if i in numbers else ""}>{cell}</td>'
                                    for i, cell in enumerate(r)) + "</tr>" for r in rows)
    return f"<div class=scroll><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def facts(pairs: list[tuple[str, str]]) -> str:
    return "<dl class=facts>" + "".join(f"<dt>{esc(k)}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"


def select(name: str, title: str, options: list[tuple[str, str]], value: str = "") -> str:
    items = "".join(f'<option value="{esc(v)}"{" selected" if v == value else ""}>{esc(t)}</option>'
                    for v, t in options)
    return f'<div class=field><label for="{name}">{esc(title)}</label>' \
           f'<select id="{name}" name="{name}">{items}</select></div>'


def text(name: str, title: str, value: str = "", *, rows: int = 0, required: bool = False,
         placeholder: str = "", kind: str = "text", limit: int = 3000) -> str:
    extra = f'id="{name}" name="{name}" maxlength={limit}{" required" if required else ""}' \
            f' placeholder="{esc(placeholder)}"'
    field = f"<textarea {extra} rows={rows}>{esc(value)}</textarea>" if rows else \
        f'<input type={kind} {extra} value="{esc(value)}">'
    return f'<div class=field><label for="{name}">{esc(title)}</label>{field}</div>'


def filters(action: str, *fields: str) -> str:
    return f'<form class=filters method=get action="{action}" role=search>{"".join(fields)}' \
           "<div style='flex:none;min-width:0' class=field><button>Filter</button></div></form>"


def pager(action: str, number: int, size: int, total: int, **params: str) -> str:
    last = max(1, (total + size - 1) // size)
    if last == 1:
        return f"<p class=muted>{total} in total</p>"
    keep = {k: v for k, v in params.items() if v}

    def link(n: int, name: str) -> str:
        return f'<a class="btn ghost" href="{action}?{esc(urlencode({**keep, "page": n}))}">{name}</a>'

    return (f'<nav class=row aria-label="Pages" style="margin-top:12px">'
            f'{link(number - 1, "Previous") if number > 1 else ""}'
            f"<span class=muted>Page {number} of {last}, {total} in total</span>"
            f'{link(number + 1, "Next") if number < last else ""}</nav>')


def departments() -> list[tuple[str, str]]:
    return [("", "All departments"), *definitions.DEPARTMENTS.items()]


def data(value: Any) -> str:
    return f"<pre class=code>{esc(json.dumps(value, indent=2, default=str, ensure_ascii=False))}</pre>"


def kpi(name: str, value: str, note: str = "", href: str = "") -> str:
    inner = f"<div class=l>{esc(name)}</div><div class=v>{esc(value)}</div><div class=s>{esc(note)}</div>"
    return f'<a class="card kpi" style="color:inherit;display:block" href="{href}">{inner}</a>' \
        if href else f'<div class="card kpi">{inner}</div>'


def metrics_table(rows: list[dict]) -> str:
    """Each figure with its source, window and age. A missing one says why."""
    out = []
    for m in rows:
        value = '<span class=muted>not available</span>' if m["value"] is None else \
            f"<b>{esc(f'{m['value']:,}' if isinstance(m['value'], int) else m['value'])}</b>" \
            + (f' <span class=muted>of {esc(m["denominator"])}</span>'
               if m["denominator"] is not None else "") \
            + (f' <span class=muted>{esc(m["unit"])}</span>' if m["unit"] != "count" else "")
        out.append([esc(m["label"]), value, esc(m["window"]),
                    esc(m["source"]) + (f'<div class=muted>{esc(m["gap"])}</div>' if m["gap"] else ""),
                    when(m["fresh_as_of"]) if m["fresh_as_of"] else '<span class=muted>no data</span>'])
    return table(["Figure", "Value", "Window", "Source", "Newest data"], out, "No figures.")


def task_rows(rows: list[dict]) -> str:
    return table(
        ["Task", "State", "Owner", "Instance", "Why this agent", "Updated"],
        [[f'<a href="{ROOT}/activity/{r["task_id"]}">#{r["task_id"]} {esc(r["title"])}</a>',
          pill(r["state"]) + (f'<div class=muted>{esc(r["state_reason"][:140])}</div>'
                              if r["state_reason"] else ""),
          f'<a href="{ROOT}/agents/{esc(r["agent_key"])}">{esc(r["agent_name"])}</a>'
          f'<div class=muted>{"run by code" if r["execution_mode"] != "model" else esc(label(r["department"]))}</div>',
          f'<code title="{esc(r["instance_key"])}">{esc(str(r["instance_key"])[:8])}</code>',
          f'<span class=muted>{esc(r["assignment_reason"])}</span>', when(r["updated_at"])]
         for r in rows], "No tasks match. Ask for one in the Console.")
