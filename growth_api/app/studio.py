"""Long-form drafts: articles and posts for channels without automatic posting (Dev.to, Medium,
Hashnode, blog, TradingView, Quora, WhatsApp). Preview, edit, regenerate with an instruction, approve
or schedule; everything passes the compliance gate. Short posts, carousels and videos for connected
platforms are made on the content pipeline's Generate with AI."""
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import compliance, llm
from .auth import audit, current_user
from .common import require_editor, save_draft
from .dashboard import pending_count
from .db import one, q
from .ui import admin_page, esc

router = APIRouter(prefix="/admin/studio", dependencies=[Depends(require_editor)])
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")
AUTO_CHANNELS = {"telegram", "discord", "x", "linkedin", "facebook", "devto"}

PLATFORMS = [  # (key, label, group)
    ("x", "X", "Short"), ("threads", "Threads", "Short"), ("linkedin", "LinkedIn", "Short"),
    ("facebook", "Facebook", "Short"), ("telegram", "Telegram", "Community"), ("discord", "Discord", "Community"),
    ("whatsapp", "WhatsApp channel", "Community"), ("reddit", "Reddit", "Community"), ("quora", "Quora", "Community"),
    ("instagram", "Instagram carousel", "Visual"), ("youtube_short", "YouTube Short", "Video"),
    ("reels", "Instagram Reel", "Video"), ("youtube", "YouTube video", "Video"),
    ("devto", "Dev.to", "Long-form"), ("medium", "Medium", "Long-form"), ("hashnode", "Hashnode", "Long-form"),
    ("blog", "Blog", "Long-form"), ("tradingview", "TradingView idea", "Long-form"),
]
LABEL = {k: v for k, v, _ in PLATFORMS}
#: The channels this page offers. Short posts, carousels and videos for every connected platform
#: (X, LinkedIn, Instagram, TikTok, Pinterest, YouTube, ...) are made on Create -> Generate with
#: AI, which writes per destination and routes to automatic posting; offering them here too made
#: two forms for one job. What remains is what only this page does: long-form articles and the
#: channels with no posting API, which land in the manual queue. `generate` still accepts every
#: key in LABEL, so older batches and any caller that posts a short-form channel keep working.
FORM_CHANNELS = ("devto", "medium", "hashnode", "blog", "tradingview", "quora", "whatsapp")
DEFAULT_PLATFORMS = ["devto", "medium", "blog"]
ANGLE_LABELS = [("educational", "Educational"), ("feature", "Feature spotlight"), ("myth", "Myth-busting"),
                ("founder", "Founder / build in public"), ("howto", "How-to"), ("india_tax", "India crypto tax"),
                ("comparison", "Comparison")]
EDU_TOPICS = [
    "Why most crypto backtests lie: overfitting in one example",
    "Fees and slippage: how a great backtest turns negative",
    "Paper trading first: what 2 weeks of paper trading tells you",
    "Position sizing basics for crypto derivatives",
    "Using an ML model as a filter, not a crystal ball",
    "API key safety: trade-only keys and reading your security log",
    "Walk-forward testing vs a single backtest",
    "How 1% TDS changes the math of frequent trading in India",
]


def _features() -> list[str]:
    f = json.loads((Path(__file__).parent / "data" / "product_facts.json").read_text())
    return [c.split(":")[0].split(" (")[0][:70] for c in f["capabilities"]]


# ---------------- previews ----------------

def _paras(text: str) -> str:
    return "".join(f"<p style='margin:0 0 8px'>{esc(p)}</p>" for p in text.split("\n") if p.strip())


def _slides(body: str):
    slides, caption, cur = [], [], None
    for line in body.splitlines():
        m = re.match(r"^\s*(?:\*\*)?(?:slide\s*(\d+)|(\d+)[.)])\s*(?:\*\*)?\s*[:\-–]?\s*(.*)$", line, re.I)
        if m:
            cur = m.group(3).strip()
            slides.append(cur)
        elif re.match(r"^\s*(?:\*\*)?caption", line, re.I):
            cur = None
            rest = re.sub(r"^\s*(?:\*\*)?caption(?:\*\*)?\s*[:\-–]?\s*", "", line, flags=re.I)
            if rest:
                caption.append(rest)
        elif cur is not None and line.strip() and not slides[-1]:
            slides[-1] = line.strip()
        elif cur is None and slides:
            caption.append(line)
    return slides, "\n".join(caption).strip()


def preview(d) -> str:
    ch, body, subj = d["channel"], d["body"], d["subject"] or ""
    if ch in ("x", "threads"):
        limit = 280 if ch == "x" else 500
        n = len(body)
        warn = f'<div class=badbox>{n} characters: over the {limit} limit. Shorten or regenerate.</div>' if n > limit and ch == "x" else ""
        return f"""<div style="border:1px solid var(--line);border-radius:14px;padding:12px;max-width:520px">
<div class=row><div style="width:36px;height:36px;border-radius:50%;background:var(--accent)"></div>
<div><b>VyomQuant</b> <span class=muted>@vyomquant</span></div></div>
<div style="margin-top:8px;white-space:pre-wrap">{esc(body)}</div><div class=muted style="margin-top:6px">{n}/{limit}</div></div>{warn}"""
    if ch in ("linkedin", "facebook"):
        return f"""<div style="border:1px solid var(--line);border-radius:10px;padding:14px;max-width:560px">
<div class=row><div style="width:40px;height:40px;border-radius:6px;background:var(--accent)"></div>
<div><b>{'Narendra · Founder, VyomQuant' if ch == 'linkedin' else 'VyomQuant'}</b><div class=muted>now</div></div></div>
<div style="margin-top:10px;white-space:pre-wrap">{esc(body)}</div></div>"""
    if ch == "instagram":
        slides, caption = _slides(body)
        if len(slides) >= 2:
            tiles = "".join(f"""<div style="flex:0 0 200px;height:200px;border-radius:10px;padding:16px;display:flex;flex-direction:column;
justify-content:space-between;background:linear-gradient(135deg,#0b1d3a,#1e4fa3);color:#fff">
<div style="font-size:11px;opacity:.7">{i}/{len(slides)}</div><div style="font-weight:700;font-size:16px;line-height:1.25">{esc(t)}</div>
<div style="font-size:11px;opacity:.7">VyomQuant</div></div>""" for i, t in enumerate(slides, 1))
            return f"""<div style="display:flex;gap:10px;overflow-x:auto;padding-bottom:6px">{tiles}</div>
<div class=muted style="margin:6px 0">Slide text preview. Design the slides from this text (branded image export comes next).</div>
<div style="white-space:pre-wrap">{esc(caption or body)}</div>"""
    if ch in ("youtube_short", "reels"):
        return f"""<div class=row style="align-items:flex-start"><div style="width:150px;height:266px;border-radius:18px;flex:0 0 auto;
background:linear-gradient(180deg,#111,#2a2a2a);color:#fff;padding:12px;font-size:12px;display:flex;align-items:flex-end">
<b>{esc(subj)[:80]}</b></div><div style="flex:1;min-width:240px;white-space:pre-wrap;font-size:14px">{esc(body)}</div></div>"""
    if ch == "reddit":
        return f"""<div style="border:1px solid var(--line);border-radius:8px;padding:12px;max-width:640px">
<div class=muted>r/algotrading · Posted by u/vyomquant</div><div style="font-weight:700;font-size:17px;margin:6px 0">{esc(subj)}</div>
{_paras(body)}</div>"""
    if ch in ("devto", "medium", "hashnode", "blog", "tradingview", "quora", "youtube"):
        return f"""<div style="max-width:680px"><div style="font-weight:800;font-size:20px;margin-bottom:8px">{esc(subj)}</div>
<div style="max-height:340px;overflow:auto;border-left:3px solid var(--line);padding-left:12px">{_paras(body)}</div></div>"""
    return f'<div style="white-space:pre-wrap;max-width:640px">{esc(body)}</div>'


def _compliance_html(d) -> str:
    c = d["compliance"] or {}
    out = ""
    if c.get("blocking"):
        out += "<div class=badbox><b>Blocked by compliance:</b> " + ", ".join(
            f"{esc(b['rule'])} (“{esc(b['match'])}”)" for b in c["blocking"]) + ". Edit or regenerate.</div>"
    notes = [w for w in c.get("warnings", []) if w["rule"] not in ("asci_disclaimer_added", "unsubscribe_added")]
    if notes:
        out += "<div class=warnbox>" + ", ".join(f"{esc(w['rule'])}: “{esc(w['match'])}”" for w in notes) + "</div>"
    if any(w["rule"] == "asci_disclaimer_added" for w in c.get("warnings", [])):
        out += "<div class=muted>ASCI risk disclaimer added automatically.</div>"
    return out


STATUS_PILL = {"pending": ("Needs review", "warn"), "approved": ("Approved", "ok"), "sent": ("Posted", "ok"),
               "rejected": ("Rejected", "bad"), "failed": ("Failed", "bad")}


def card(d, batch) -> str:
    label, cls = STATUS_PILL.get(d["status"], (d["status"], ""))
    when = f' · scheduled {esc(d["sched"])}' if d.get("sched") else ""
    how = "auto-posts when approved" if d["channel"] in AUTO_CHANNELS else "goes to the Post manually queue"
    blocked = bool((d["compliance"] or {}).get("blocking"))
    actions = "" if d["status"] in ("sent",) else f"""
<form method=post action="/admin/studio/draft/{d['id']}" class=row style="margin-top:10px">
  <button name=action value=approve class=ok {'disabled' if blocked else ''}>Approve now</button>
  <input type=datetime-local name=when style="width:auto">
  <button name=action value=schedule class=ghost {'disabled' if blocked else ''}>Schedule</button>
  <button name=action value=reject class=bad>Reject</button>
</form>"""
    return f"""<div class=card id="d{d['id']}">
<div class=row style="justify-content:space-between"><b>{esc(LABEL.get(d['channel'], d['channel']))}</b>
<span><span class="pill {cls}">{label}</span><span class=muted>{when} · {how}</span></span></div>
<div style="margin-top:12px">{preview(d)}</div>{_compliance_html(d)}
<details style="margin-top:10px"><summary class=muted style="cursor:pointer">Edit text or regenerate</summary>
<form method=post action="/admin/studio/draft/{d['id']}" style="margin-top:8px">
  <label>Title / subject</label><input name=subject value="{esc(d['subject'])}">
  <label>Text</label><textarea name=body rows=10>{esc(d['body'])}</textarea>
  <div class=row style="margin-top:8px"><button name=action value=save class=ghost>Save edits</button></div>
  <label style="display:block;margin-top:12px">Regenerate with an instruction (optional)</label>
  <div class=row><input name=instruction placeholder="e.g. shorter, more technical, add an example, Hinglish" style="flex:1">
  <button name=action value=regenerate class=ghost onclick="this.textContent='Regenerating…'">Regenerate</button></div>
</form></details>{actions}</div>"""


# ---------------- pages ----------------

@router.get("", response_class=HTMLResponse)
def studio_home(msg: str = ""):
    feats = "".join(f'<span class=chip data-topic="{esc(t)}" data-angle="feature">{esc(t)}</span>' for t in _features())
    edu = "".join(f'<span class=chip data-topic="{esc(t)}" data-angle="educational">{esc(t)}</span>' for t in EDU_TOPICS)
    groups = {}
    for k, label, g in PLATFORMS:
        if k not in FORM_CHANNELS:
            continue
        groups.setdefault(g, []).append(
            f'<label class=chk><input type=checkbox name=platforms value="{k}" {"checked" if k in DEFAULT_PLATFORMS else ""}>{label}</label>')
    plat_html = "".join(f'<div style="margin:6px 0"><span class=muted style="display:inline-block;width:90px">{g}</span>{"".join(v)}</div>'
                        for g, v in groups.items())
    angles = "".join(f'<option value="{k}">{v}</option>' for k, v in ANGLE_LABELS)
    batches = q(f"""SELECT b.id, b.topic, b.angle, to_char(b.created_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') at,
                      count(d.id) total, count(d.id) FILTER (WHERE d.status='pending') pending,
                      count(d.id) FILTER (WHERE d.status IN ('approved','sent')) done
                    FROM content_batches b LEFT JOIN drafts d ON d.batch_id=b.id
                    GROUP BY b.id ORDER BY b.id DESC LIMIT 15""")
    rows = "".join(f"""<tr><td><a href="/admin/studio/{b['id']}">{esc(b['topic'])}</a><div class=muted>{esc(dict(ANGLE_LABELS).get(b['angle'], b['angle']))}</div></td>
<td>{b['at']}</td><td>{b['total']}</td><td>{b['pending']}</td><td>{b['done']}</td></tr>""" for b in batches) \
        or "<tr><td colspan=5 class=muted>Nothing yet. Create your first batch above.</td></tr>"
    flash = f"<div class=flash>{esc(msg)}</div>" if msg else ""
    body = f"""<h1>Long-form drafts</h1>{flash}
<p class=muted>Articles and posts for channels without automatic posting: Dev.to, Medium,
Hashnode, the blog, TradingView ideas, Quora and the WhatsApp channel. Approved drafts go to
<a href="/admin/social/manual-queue">Manual posting</a> (Dev.to posts automatically).
Short posts, carousels and videos for X, LinkedIn, Instagram, Facebook, Threads, TikTok,
Pinterest, YouTube and the rest are made on <a href="/admin/pipeline/create">Generate with AI</a>.</p>
<form method=post action="/admin/studio/generate" class=card id=gen>
  <label>Topic: what should the posts be about?</label>
  <textarea name=topic id=topic rows=2 required placeholder="e.g. A walk-through of walk-forward testing, with one worked example"></textarea>
  <div style="margin:8px 0"><span class=muted>Feature ideas:</span> {feats}</div>
  <div style="margin:4px 0 12px"><span class=muted>Educational ideas:</span> {edu}</div>
  <div class=row><div style="flex:1;min-width:220px"><label>Angle</label><select name=angle id=angle>{angles}</select></div></div>
  <div style="margin-top:12px"><label>Platforms</label>{plat_html}
  <span class=muted><a href="#" onclick="document.querySelectorAll('[name=platforms]').forEach(c=>c.checked=true);return false">select all</a> ·
  <a href="#" onclick="document.querySelectorAll('[name=platforms]').forEach(c=>c.checked=false);return false">none</a></span></div>
  <div class=row style="margin-top:14px"><button id=go>Generate drafts</button>
  <span class=muted>Takes 20–60 seconds. Every draft goes through the compliance check and waits for your approval.</span></div>
</form>
<h2>Recent batches</h2><div class=card><table><tr><th>Topic</th><th>Created</th><th>Drafts</th><th>To review</th><th>Approved / posted</th></tr>{rows}</table></div>
<script>
document.querySelectorAll('.chip[data-topic]').forEach(c => c.onclick = () => {{
  document.getElementById('topic').value = c.dataset.topic; document.getElementById('angle').value = c.dataset.angle; }});
document.getElementById('gen').onsubmit = e => {{
  if (!document.querySelector('[name=platforms]:checked')) {{ alert('Pick at least one platform'); e.preventDefault(); return; }}
  const b = document.getElementById('go'); b.disabled = true; b.textContent = 'Generating…'; }};
</script>"""
    return admin_page("Long-form drafts", body, "studio", pending_count())


def _generate_one(topic, angle, ch, instruction=None):
    try:
        return ch, llm.draft_content(topic, ch, angle, instruction), None
    except Exception as e:  # noqa: BLE001  (one platform failing must not lose the others)
        return ch, None, str(e)[:200]


@router.post("/generate")
def generate(topic: str = Form(...), angle: str = Form("educational"), platforms: list[str] = Form(...)):
    topic = topic.strip()[:500]
    platforms = [p for p in dict.fromkeys(platforms) if p in LABEL]
    if not topic or not platforms:
        raise HTTPException(400, "topic and at least one platform are required")
    batch = one("INSERT INTO content_batches (topic, angle) VALUES (%s,%s) RETURNING id", (topic, angle))
    with ThreadPoolExecutor(max_workers=min(6, len(platforms))) as pool:
        results = list(pool.map(lambda ch: _generate_one(topic, angle, ch), platforms))
    failed = []
    for ch, d, err in results:
        if err or not d or not d.get("body"):
            failed.append(LABEL[ch])
            continue
        row = save_draft("content", ch, d.get("title"), d["body"])
        q("UPDATE drafts SET batch_id=%s WHERE id=%s", (batch["id"], row["id"]))
    msg = f"?failed={','.join(failed)}" if failed else ""
    return RedirectResponse(f"/admin/studio/{batch['id']}{msg}", status_code=303)


@router.get("/{batch_id}", response_class=HTMLResponse)
def batch_page(batch_id: int, failed: str = ""):
    b = one("SELECT * FROM content_batches WHERE id=%s", (batch_id,))
    if not b:
        raise HTTPException(404)
    drafts = q(f"""SELECT d.*, to_char(d.scheduled_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') sched FROM drafts d
                   WHERE batch_id=%s ORDER BY array_position(%s::text[], d.channel), d.id""",
               (batch_id, [k for k, _, _ in PLATFORMS]))
    pend = [d for d in drafts if d["status"] == "pending" and not (d["compliance"] or {}).get("blocking")]
    fail_html = f"<div class=badbox>Could not generate: {esc(failed)}. Try again from the studio.</div>" if failed else ""
    body = f"""<div class=row style="justify-content:space-between"><div><a href="/admin/studio" class=muted>← Long-form drafts</a>
<h1 style="margin-top:6px">{esc(b['topic'])}</h1><div class=muted>{esc(dict(ANGLE_LABELS).get(b['angle'], b['angle']))} · {len(drafts)} drafts</div></div>
<form method=post action="/admin/studio/{batch_id}/approve-all"><button class=ok {'disabled' if not pend else ''}>Approve all {len(pend)} ready</button></form></div>
{fail_html}{''.join(card(d, b) for d in drafts) or '<div class=card muted>No drafts in this batch.</div>'}"""
    return admin_page(b["topic"][:40], body, "studio", pending_count())


@router.post("/{batch_id}/approve-all")
def approve_all(batch_id: int):
    for d in q("SELECT id, compliance FROM drafts WHERE batch_id=%s AND status='pending'", (batch_id,)):
        if not (d["compliance"] or {}).get("blocking"):
            q("UPDATE drafts SET status='approved', decided_at=now(), scheduled_at=NULL, decided_by=%s WHERE id=%s",
              (current_user()["id"], d["id"]))
    audit("content_approve_all", f"batch #{batch_id}")
    return RedirectResponse(f"/admin/studio/{batch_id}", status_code=303)


@router.post("/draft/{draft_id}")
async def draft_action(draft_id: int, request: Request):
    form = await request.form()
    action = form.get("action")
    d = one("SELECT d.*, b.topic, b.angle FROM drafts d LEFT JOIN content_batches b ON b.id=d.batch_id WHERE d.id=%s", (draft_id,))
    if not d:
        raise HTTPException(404)
    back = f"/admin/studio/{d['batch_id']}#d{draft_id}" if d["batch_id"] else "/approvals"

    def recheck(body):
        r = compliance.check(body, d["channel"], d["kind"])
        return r, (r.fixed_text or body)

    if action in ("save", "regenerate"):
        if action == "regenerate":
            _, new, err = _generate_one(d["topic"] or d["subject"] or "", d["angle"], d["channel"], form.get("instruction") or None)
            if err or not new:
                raise HTTPException(502, f"Regeneration failed: {err}")
            subject, body = new.get("title"), new["body"]
        else:
            subject, body = form.get("subject") or None, form.get("body") or ""
        r, final = recheck(body)
        q("""UPDATE drafts SET subject=%s, body=%s, compliance=%s, status='pending', scheduled_at=NULL, decided_at=NULL
             WHERE id=%s""", (subject, final, json.dumps(r.as_dict()), draft_id))
    elif action in ("approve", "schedule"):
        r, final = recheck(d["body"])
        if not r.ok:
            raise HTTPException(400, f"Blocked by compliance: {r.blocking}")
        when = (form.get("when") or "").strip()
        if action == "schedule" and not when:
            raise HTTPException(400, "Pick a date and time to schedule")
        q(f"""UPDATE drafts SET status='approved', decided_at=now(), body=%s, decided_by=%s,
              scheduled_at = CASE WHEN %s='' THEN NULL ELSE (%s::timestamp AT TIME ZONE '{TZ}') END WHERE id=%s""",
          (final, current_user()["id"], when if action == "schedule" else "", when or "2000-01-01T00:00", draft_id))
    elif action == "reject":
        q("UPDATE drafts SET status='rejected', decided_at=now(), scheduled_at=NULL, decided_by=%s WHERE id=%s",
          (current_user()["id"], draft_id))
    else:
        raise HTTPException(400, "unknown action")
    audit(f"content_{action}", f"draft #{draft_id} ({d['channel']})", (form.get("when") or "") if action == "schedule" else "")
    return RedirectResponse(back, status_code=303)
