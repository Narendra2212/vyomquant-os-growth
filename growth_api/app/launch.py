"""Launch platforms tracker + copy kit, crypto ecosystem partners, competitor comparison pages,
and the manual posting queue for platforms without safe posting APIs."""
import html
import json
import os
from pathlib import Path

from fastapi import APIRouter, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from . import compliance, llm
from .auth import audit
from .common import require_editor, require_key, save_draft
from .db import one, q
from .ui import admin_page

router = APIRouter()
DATA = Path(__file__).parent / "data"

# Platforms n8n publishes to automatically; everything else lands in the manual queue.
AUTO_CHANNELS = {"telegram", "discord", "x", "linkedin", "facebook", "devto"}
MANUAL_CHANNELS = {"instagram", "threads", "youtube_short", "reels", "youtube", "reddit", "quora",
                   "whatsapp", "medium", "hashnode", "tradingview", "peerlist", "indiehackers"}


@router.post("/launch/seed", dependencies=[Depends(require_key)])
def seed():
    rows = json.loads((DATA / "launch_platforms.json").read_text())
    for r in rows:
        q("""INSERT INTO launch_platforms (slug,name,url,category,priority,wave,needs,notes)
             VALUES (%(slug)s,%(name)s,%(url)s,%(category)s,%(priority)s,%(wave)s,%(needs)s,%(notes)s)
             ON CONFLICT (slug) DO UPDATE SET name=EXCLUDED.name, url=EXCLUDED.url, needs=EXCLUDED.needs,
               notes=EXCLUDED.notes, category=EXCLUDED.category""", r)
    partners = json.loads((DATA / "partners.json").read_text())
    for p in partners:
        q("""INSERT INTO contacts (kind, name, channel_url, platform, stage, source, owner_notes)
             VALUES ('partner',%s,%s,%s,'new','seed',%s) ON CONFLICT (channel_url) DO NOTHING""",
          (p["name"], p["url"], p["type"], p["angle"]))
    return {"platforms": len(rows), "partners": len(partners)}


@router.post("/launch/kit", dependencies=[Depends(require_key)])
def make_kit():
    kit = llm.launch_kit(json.loads((DATA / "competitors.json").read_text()))
    checks = {}
    for k, v in kit.items():
        texts = v if isinstance(v, list) else [v]
        for t in texts:
            if isinstance(t, str):
                r = compliance.check(t, "email", "launch")
                if r.blocking:
                    checks[k] = r.blocking
    kit["_compliance_blocking"] = checks
    q("""INSERT INTO launch_kit (id, kit) VALUES (1, %s)
         ON CONFLICT (id) DO UPDATE SET kit=EXCLUDED.kit, created_at=now()""", (json.dumps(kit),))
    return {"fields": [k for k in kit if not k.startswith("_")], "blocking": checks}


@router.get("/launch/next", dependencies=[Depends(require_key)])
def next_up(limit: int = 6):
    return q("""SELECT slug, name, url, category, wave, needs FROM launch_platforms
                WHERE status IN ('todo','ready') ORDER BY wave, priority, slug LIMIT %s""", (limit,))


@router.get("/admin/launch", response_class=HTMLResponse, dependencies=[Depends(require_editor)])
def admin_launch():
    rows = q("SELECT * FROM launch_platforms ORDER BY wave, priority, slug")
    kit = (one("SELECT kit FROM launch_kit WHERE id=1") or {}).get("kit") or {}
    waves = {0: "Week -2: foundations", 1: "Week -1: pre-launch", 2: "Launch week", 3: "Week +1", 4: "Ongoing"}
    out, cur = [], None
    for r in rows:
        if r["wave"] != cur:
            cur = r["wave"]
            out.append(f"<h3>{waves.get(cur, cur)}</h3>")
        done = r["status"] in ("submitted", "live", "skipped")
        out.append(f"""<div class=card style="opacity:{.55 if done else 1}"><b><a href="{html.escape(r['url'] or '#')}" target=_blank>
          {html.escape(r['name'])}</a></b> <span class=muted>· {r['category']} · P{r['priority']} · {r['status']}</span>
          <div class=muted>{html.escape(r['needs'] or '')} {html.escape(r['notes'] or '')}</div>
          <form method=post action="/admin/launch/{r['slug']}" style="display:flex;gap:6px">
          <input name=listing_url placeholder="listing URL (optional)" value="{html.escape(r['listing_url'] or '')}">
          <select name=status style="width:140px">{''.join(f'<option {"selected" if s == r["status"] else ""}>{s}</option>' for s in ("todo", "ready", "submitted", "live", "skipped"))}</select>
          <button>Save</button></form></div>""")
    kit_html = "".join(f"<div class=card><div class=muted>{html.escape(k)}</div><pre style='white-space:pre-wrap'>"
                       f"{html.escape(json.dumps(v, ensure_ascii=False, indent=1) if not isinstance(v, str) else v)}</pre></div>"
                       for k, v in kit.items() if not k.startswith("_"))
    return admin_page("Launch", f"""<h1>Launch tracker</h1>
{''.join(out)}<h2 id=kit>Copy kit</h2>
<form method=post action="/admin/launch/kit" onsubmit="this.querySelector('button').disabled=true;this.querySelector('button').textContent='Generating… (about a minute)'">
<button>{'Regenerate' if kit else 'Generate'} copy kit</button>
<span class=muted>Taglines, descriptions, Product Hunt / Show HN / Reddit posts, FAQ and comparison blurbs for every platform above.</span></form>
{kit_html}""", "launch")


@router.post("/admin/launch/kit", dependencies=[Depends(require_editor)])
def admin_make_kit():
    make_kit()
    audit("launch_kit_generated")
    return RedirectResponse("/admin/launch#kit", status_code=303)


@router.post("/admin/launch/{slug}", dependencies=[Depends(require_editor)])
def update_launch(slug: str, status: str = Form(...), listing_url: str = Form("")):
    q("""UPDATE launch_platforms SET status=%s, listing_url=nullif(%s,''),
         submitted_at = CASE WHEN %s IN ('submitted','live') AND submitted_at IS NULL THEN now() ELSE submitted_at END
         WHERE slug=%s""", (status, listing_url.strip(), status, slug))
    audit("launch_status", slug, status)
    return RedirectResponse("/admin/launch", status_code=303)


# ---------------- partners (exchanges, tools, media) ----------------

@router.post("/partners/draft", dependencies=[Depends(require_key)])
def partner_drafts(limit: int = 3):
    rows = q("""SELECT * FROM contacts WHERE kind='partner' AND stage='new'
                AND coalesce(owner_notes,'') NOT ILIKE '%%competitor%%' ORDER BY id LIMIT %s""", (limit,))
    for p in rows:
        d = llm.partner_pitch({"name": p["name"], "type": p["platform"], "angle": p["owner_notes"], "url": p["channel_url"]})
        # Partner emails are rarely public: drafts go to the manual queue (send via their partner form / LinkedIn).
        save_draft("partner", "email" if p["email"] else "manual", d["subject"], d["body"], contact_id=p["id"])
        q("UPDATE contacts SET stage='drafted' WHERE id=%s", (p["id"],))
    return {"drafted": len(rows)}


# ---------------- competitor comparison pages (SEO) ----------------

@router.post("/content/comparison", dependencies=[Depends(require_key)])
def comparison(competitor: str | None = None):
    comps = json.loads((DATA / "competitors.json").read_text())
    if not competitor:
        done = {r["subject"] for r in q("SELECT subject FROM drafts WHERE kind='content' AND channel='blog' AND subject LIKE 'VyomQuant vs %%'")}
        competitor = next((c for c in comps if f"VyomQuant vs {c}" not in done), None)
        if not competitor:
            return {"drafted": 0}
    d = llm.comparison_page(competitor)
    row = save_draft("content", "blog", f"VyomQuant vs {competitor}", d["body"])
    return {"drafted": 1, "competitor": competitor, "draft": row}


# ---------------- manual posting queue ----------------

def legacy_manual_cards() -> tuple[int, str]:
    """Approved drafts a person posts by hand (Quora, Medium, Hashnode, blog, ...), as cards.

    Rendered inside the one manual-posting queue (socialui.manual_queue) beside the social
    posts that need pasting, so there is one place to post by hand rather than two pages.
    Returns (how many are due now, html)."""
    tz = os.getenv("DISPLAY_TZ", "Asia/Kolkata")
    rows = q(f"""SELECT d.*, c.name, c.channel_url, to_char(d.scheduled_at AT TIME ZONE '{tz}', 'DD Mon HH24:MI') sched,
                   (d.scheduled_at IS NOT NULL AND d.scheduled_at > now()) later
                FROM drafts d LEFT JOIN contacts c ON c.id=d.contact_id
                WHERE d.status='approved' AND (d.channel = ANY(%s) OR d.channel IN ('manual','blog'))
                ORDER BY d.scheduled_at NULLS FIRST, d.decided_at LIMIT 100""", (list(MANUAL_CHANNELS),))

    def card(r):
        return f"""<div class=card><div class=row style="justify-content:space-between"><span><span class=pill>{html.escape(r['channel'])}</span>
      <span class=muted>#{r['id']} · {r['kind']}{(' · ' + html.escape(r['name'] or '') + ' · <a href="' + html.escape(r['channel_url'] or '#') + '" target=_blank>link</a>') if r['name'] else ''}</span></span>
      <span class=muted>{('Scheduled ' + r['sched']) if r['sched'] else ''}</span></div>
      <b>{html.escape(r['subject'] or '')}</b><textarea rows=8 onclick="this.select()">{html.escape(r['body'])}</textarea>
      <div class=row style="margin-top:8px"><button type=button class=ghost onclick="navigator.clipboard.writeText(this.closest('.card').querySelector('textarea').value);this.textContent='Copied'">Copy text</button>
      <form method=post action="/admin/manual/{r['id']}"><button class=ok>Mark posted / sent</button></form></div></div>"""
    due = [r for r in rows if not r["later"]]
    later = [r for r in rows if r["later"]]
    out = "".join(card(r) for r in due) or "<div class=card muted>Nothing waiting.</div>"
    if later:
        out += f"<h3>Scheduled for later ({len(later)})</h3>" + "".join(card(r) for r in later)
    return len(due), out


@router.get("/admin/manual", dependencies=[Depends(require_editor)])
def manual_queue():
    """Merged into the one manual-posting queue."""
    return RedirectResponse("/admin/social/manual-queue#drafts", status_code=303)


@router.post("/admin/manual/{draft_id}", dependencies=[Depends(require_editor)])
def manual_done(draft_id: int):
    q("UPDATE drafts SET status='sent', sent_at=now() WHERE id=%s", (draft_id,))
    d = one("SELECT contact_id, kind, channel FROM drafts WHERE id=%s", (draft_id,))
    audit("marked_posted", f"draft #{draft_id} ({d['channel'] if d else '?'})")
    if d and d["kind"] == "partner" and d["contact_id"]:
        q("UPDATE contacts SET stage='contacted' WHERE id=%s", (d["contact_id"],))
    return RedirectResponse("/admin/social/manual-queue#drafts", status_code=303)
