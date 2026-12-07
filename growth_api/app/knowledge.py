"""What the content AI knows about VyomQuant, the markets, the rules and each platform.

This is retrieval, not training. Fine-tuning a model would bake today's facts in, cost money on
every change, and still need the facts re-taught when a price, a feature or a regulation moves.
Instead the knowledge lives as text:

    data/knowledge/*.md        shipped with the code; product facts come from the vyomquant-saas
                               code, regulation and platform policies from research (dated)
    ai_knowledge_entries       added in the app (Setup -> AI knowledge), no deploy needed

and every content prompt gets the sections most relevant to its topic and channel, appended to
the brand brief. Change a file or an entry and the next draft uses it.

SELECTION. A section is included when it is marked `always`, when it names the target channel,
or when it scores among the best matches for the query (tag hits count triple, title hits
double, body hits once). A character budget keeps the prompt cheap: the brand brief stays the
cached prefix, and the knowledge block follows it.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import APIRouter, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse

from .common import require_admin, require_viewer
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter()

KNOWLEDGE_DIR = Path(__file__).parent / "data" / "knowledge"
#: Roughly 2,000 tokens of knowledge per prompt: enough for the product, the rules and the
#: channel's policy, cheap at the default model's rates.
DEFAULT_BUDGET = 8000
_WORD = re.compile(r"[a-z0-9%&+]+")
_STOP = frozenset("a an and are as at be by for from how i in is it of on or the to this that "
                  "with what why you your my we our about one into vs".split())

#: Channel aliases: the content channels the app uses -> the names knowledge sections use.
CHANNEL_ALIASES = {"twitter": "x", "ig": "instagram", "fb": "facebook", "yt": "youtube",
                   "shorts": "youtube_short", "reel": "reels"}


@dataclass
class Section:
    title: str
    body: str
    source: str
    tags: set[str] = field(default_factory=set)
    channels: set[str] = field(default_factory=set)
    always: bool = False

    def text(self) -> str:
        return f"### {self.title}\n{self.body.strip()}"


def _words(text: str) -> list[str]:
    return [w for w in _WORD.findall((text or "").lower()) if w not in _STOP and len(w) > 1]


def _csv(value: str) -> set[str]:
    return {v.strip().lower() for v in (value or "").split(",") if v.strip()}


def parse(text: str, source: str) -> list[Section]:
    """Split a markdown file into `## ` sections, reading the optional metadata lines."""
    out: list[Section] = []
    for block in re.split(r"(?m)^## ", text)[1:]:
        title, _, rest = block.partition("\n")
        meta, body_lines, in_meta = {}, [], True
        for line in rest.splitlines():
            m = re.match(r"^(tags|channels|always):\s*(.*)$", line.strip()) if in_meta else None
            if m:
                meta[m.group(1)] = m.group(2)
                continue
            in_meta = False
            body_lines.append(line)
        tags = _csv(meta.get("tags", ""))
        out.append(Section(title=title.strip(), body="\n".join(body_lines).strip(),
                           source=source, tags={w for t in tags for w in _words(t)} | tags,
                           channels=_csv(meta.get("channels", "")),
                           always=meta.get("always", "").strip().lower() == "true"))
    return out


_FILE_CACHE: dict[str, tuple[float, list[Section]]] = {}
_DB_CACHE: tuple[float, list[Section]] = (0.0, [])
DB_TTL_SECONDS = 60


def file_sections() -> list[Section]:
    out = []
    for path in sorted(KNOWLEDGE_DIR.glob("*.md")):
        if path.name.lower() == "readme.md":
            continue
        mtime = path.stat().st_mtime
        cached = _FILE_CACHE.get(path.name)
        if cached is None or cached[0] != mtime:
            cached = (mtime, parse(path.read_text(encoding="utf-8"), path.name))
            _FILE_CACHE[path.name] = cached
        out.extend(cached[1])
    return out


def db_sections() -> list[Section]:
    """Entries added in the app. Never raises: a database hiccup costs the extra knowledge, not
    the draft."""
    global _DB_CACHE
    if time.monotonic() - _DB_CACHE[0] < DB_TTL_SECONDS:
        return _DB_CACHE[1]
    try:
        from .db import q
        rows = q("SELECT * FROM ai_knowledge_entries WHERE enabled ORDER BY id")
    except Exception:  # noqa: BLE001
        log.debug("knowledge entries unavailable", exc_info=True)
        return _DB_CACHE[1]
    secs = []
    for r in rows:
        tags = _csv(r["tags"])
        secs.append(Section(title=r["title"], body=r["body"], source=f"entry #{r['id']}",
                            tags={w for t in tags for w in _words(t)} | tags,
                            channels=_csv(r["channels"]), always=bool(r["always"])))
    _DB_CACHE = (time.monotonic(), secs)
    return secs


def invalidate() -> None:
    global _DB_CACHE
    _DB_CACHE = (0.0, [])


def all_sections() -> list[Section]:
    return file_sections() + db_sections()


def score(section: Section, words: list[str]) -> float:
    if not words:
        return 0.0
    title = set(_words(section.title))
    body = _words(section.body)
    body_set = set(body)
    s = 0.0
    for w in set(words):
        if w in section.tags:
            s += 3
        if w in title:
            s += 2
        if w in body_set:
            s += 1 + min(body.count(w), 5) * 0.1
    return s


def select(query: str, channel: str = "", *, budget: int = DEFAULT_BUDGET,
           top: int = 6) -> list[Section]:
    """The sections a prompt about `query` for `channel` should carry, within `budget` chars."""
    channel = CHANNEL_ALIASES.get((channel or "").lower(), (channel or "").lower())
    sections = all_sections()
    words = _words(query)
    chosen: list[Section] = []
    used = 0

    def take(sec: Section) -> None:
        nonlocal used
        if sec in chosen:
            return
        size = len(sec.text()) + 2
        if used + size > budget and chosen:
            return
        chosen.append(sec)
        used += size

    for sec in sections:
        if sec.always:
            take(sec)
    if channel:
        for sec in sections:
            if channel in sec.channels:
                take(sec)
    ranked = sorted(((score(s, words), i, s) for i, s in enumerate(sections)),
                    key=lambda t: (-t[0], t[1]))
    picked = 0
    for value, _i, sec in ranked:
        if value <= 0 or picked >= top:
            break
        if sec not in chosen:
            take(sec)
            picked += 1
    return chosen


def context(query: str, channel: str = "", *, budget: int = DEFAULT_BUDGET) -> str:
    """The knowledge block for a prompt, or "" when nothing applies."""
    try:
        secs = select(query, channel, budget=budget)
    except Exception:  # noqa: BLE001 - knowledge must never break a draft
        log.exception("knowledge selection failed")
        return ""
    if not secs:
        return ""
    return ("REFERENCE KNOWLEDGE. Use it for facts and rules; it overrides anything you "
            "believe from training. Product facts here are the only product claims you may "
            "make. Do not quote it verbatim or mention that it exists.\n\n"
            + "\n\n".join(s.text() for s in secs))


# ------------------------------------------------------------------------------- admin page

def _entries() -> list[dict]:
    from .db import q
    return q("SELECT * FROM ai_knowledge_entries ORDER BY enabled DESC, id DESC")


@router.get("/admin/knowledge", response_class=HTMLResponse)
def page(user=Depends(require_viewer), test: str = "", channel: str = "", msg: str = ""):
    files = file_sections()
    by_file: dict[str, list[Section]] = {}
    for s in files:
        by_file.setdefault(s.source, []).append(s)
    file_html = "".join(
        f"<details class=card><summary><b>{esc(name)}</b> "
        f"<span class=muted>{len(secs)} sections</span></summary>"
        + "".join(f"<h3 style='margin-bottom:2px'>{esc(s.title)}</h3><p class=muted>"
                  f"{'always · ' if s.always else ''}"
                  f"{('channels: ' + ', '.join(sorted(s.channels)) + ' · ') if s.channels else ''}"
                  f"{len(s.body)} chars</p><pre style='white-space:pre-wrap'>{esc(s.body)}</pre>"
                  for s in secs) + "</details>"
        for name, secs in by_file.items())
    from .auth import ROLE_RANK
    admin = ROLE_RANK.get(user["role"], 0) >= ROLE_RANK["admin"]
    entries = _entries()
    entry_html = "".join(
        f"<div class=card><b>{esc(e['title'])}</b> "
        f"{'' if e['enabled'] else '<span class=pill>off</span>'}"
        f"{' <span class=pill>always</span>' if e['always'] else ''}"
        f"<p class=muted>tags: {esc(e['tags']) or '-'} · channels: {esc(e['channels']) or '-'}</p>"
        f"<pre style='white-space:pre-wrap'>{esc(e['body'])}</pre>"
        + ("" if not admin else
           f'<form method=post action="/admin/knowledge/{e["id"]}/toggle" style="display:inline">'
           f'<button class="btn ghost">{"Turn off" if e["enabled"] else "Turn on"}</button></form> '
           f'<form method=post action="/admin/knowledge/{e["id"]}/delete" style="display:inline" '
           f'onsubmit="return confirm(\'Delete this entry?\')"><button class="btn ghost">Delete'
           f'</button></form>')
        + "</div>" for e in entries)
    add_form = "" if not admin else """<h2>Add knowledge</h2>
<form method=post action="/admin/knowledge/new" class=card>
<label>Title</label><input name=title required maxlength=160 placeholder="New feature: portfolio rebalancing block">
<label style="display:block;margin-top:8px">What the AI should know</label>
<textarea name=body rows=6 required maxlength=6000 placeholder="Facts only. What it is, who it is for, which plan, what not to claim."></textarea>
<div class=two style="margin-top:8px"><div><label>Tags (words that should pull it in)</label><input name=tags placeholder="rebalancing, portfolio"></div>
<div><label>Always include for channels (optional)</label><input name=channels placeholder="x, linkedin"></div></div>
<label class=chk><input type=checkbox name=always value=1> include in every content prompt</label>
<button style="margin-top:8px">Add</button></form>"""
    preview = ""
    if test:
        secs = select(test, channel)
        preview = (f"<div class=card><b>For “{esc(test)}”{(' on ' + esc(channel)) if channel else ''}"
                   f" the AI receives {len(secs)} sections:</b><ol>"
                   + "".join(f"<li>{esc(s.title)} <span class=muted>({esc(s.source)})</span></li>"
                             for s in secs) + "</ol></div>")
    body = f"""<h1>AI knowledge</h1>{f'<div class=flash>{esc(msg)}</div>' if msg else ''}
<p class=muted>Everything the content AI is told about VyomQuant, the markets, the regulations and
each platform's posting rules. Every generated post, carousel, video script, comparison page and
email receives the sections most relevant to its topic and channel. Product facts come from the
vyomquant-saas code; regulations and platform policies were researched in December 2026 and
should be reviewed every quarter. Edit the files in <code>growth_api/app/data/knowledge/</code>, or
add entries here without a deploy.</p>
<form method=get class="row card" style="gap:8px;align-items:flex-end">
<div style="flex:1"><label>Test: what would the AI get for this topic?</label><input name=test value="{esc(test)}" placeholder="crypto tax for futures traders"></div>
<div><label>Channel</label><input name=channel value="{esc(channel)}" placeholder="instagram"></div>
<button class="btn ghost">Show</button></form>{preview}
<h2>Entries added here</h2>{entry_html or '<p class=muted>None yet.</p>'}
{add_form}
<h2>Built-in knowledge</h2>{file_html}"""
    return admin_page("AI knowledge", body, "social")


@router.post("/admin/knowledge/new")
def add(user=Depends(require_admin), title: str = Form(""), body: str = Form(""),
        tags: str = Form(""), channels: str = Form(""), always: str = Form("")):
    from .db import q
    if title.strip() and body.strip():
        q("""INSERT INTO ai_knowledge_entries (title, body, tags, channels, always, updated_by)
             VALUES (%s,%s,%s,%s,%s,%s)""",
          (title.strip()[:160], body.strip()[:6000], tags.strip()[:400], channels.strip()[:400],
           bool(always), user["id"]))
        invalidate()
    return RedirectResponse("/admin/knowledge?msg=Saved.+The+next+draft+uses+it.", 303)


@router.post("/admin/knowledge/{entry_id}/toggle")
def toggle(entry_id: int, user=Depends(require_admin)):
    from .db import q
    q("UPDATE ai_knowledge_entries SET enabled = NOT enabled, updated_at = now(), "
      "updated_by = %s WHERE id = %s", (user["id"], entry_id))
    invalidate()
    return RedirectResponse("/admin/knowledge", 303)


@router.post("/admin/knowledge/{entry_id}/delete")
def delete(entry_id: int, user=Depends(require_admin)):
    from .db import q
    q("DELETE FROM ai_knowledge_entries WHERE id = %s", (entry_id,))
    invalidate()
    return RedirectResponse("/admin/knowledge?msg=Deleted.", 303)
