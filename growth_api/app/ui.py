"""Shared admin UI: layout with navigation, light/dark theme tokens, and dependency-free SVG charts."""
import html

from . import nav
from .auth import ROLE_RANK

#: Role ranks live in auth; this alias keeps the existing ui.RANK references working.
RANK = ROLE_RANK

STYLE = """
:root{--bg:#f6f7f9;--panel:#fff;--line:#e3e6eb;--text:#151a23;--muted:#667085;--accent:#2f6fde;
--ok:#1f8a5b;--warn:#b7791f;--bad:#c2410c;--chip:#eef2f8;--shadow:0 1px 2px rgba(16,24,40,.06)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#0b0f17;--panel:#131a25;--line:#243044;
--text:#e6e9ef;--muted:#8a94a6;--accent:#6ea0ff;--ok:#3fbf86;--warn:#e0b25c;--bad:#f07a54;--chip:#1b2433;--shadow:none}}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text)}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
header{position:sticky;top:0;z-index:5;background:var(--panel);border-bottom:1px solid var(--line)}
.bar{max-width:1180px;margin:auto;display:flex;align-items:center;gap:18px;padding:10px 16px;overflow-x:auto}
.brand{font-weight:700;white-space:nowrap;color:var(--text)}.brand span{color:var(--accent)}
.badge{display:inline-block;min-width:18px;padding:0 6px;border-radius:9px;background:var(--bad);color:#fff;font-size:11px;text-align:center;margin-left:4px}
main{max-width:1180px;margin:auto;padding:20px 16px 60px}h1{font-size:22px;margin:4px 0 16px}h2{font-size:17px;margin:26px 0 10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px;box-shadow:var(--shadow);margin:12px 0}
.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(170px,1fr))}
.two{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(340px,1fr))}
.kpi .v{font-size:26px;font-weight:700;margin-top:2px}.kpi .l{color:var(--muted);font-size:13px}.kpi .s{font-size:12px;color:var(--muted)}
.muted{color:var(--muted);font-size:13px}table{width:100%;border-collapse:collapse;font-size:14px}
td,th{padding:8px 6px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{color:var(--muted);font-weight:500}
input,select,textarea{width:100%;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:9px;font:inherit}
textarea{resize:vertical}label{font-size:13px;color:var(--muted)}
button,.btn{display:inline-block;padding:8px 14px;border:0;border-radius:8px;background:var(--accent);color:#fff;font:inherit;font-size:14px;cursor:pointer}
button.ghost,.btn.ghost{background:var(--chip);color:var(--text)}button.ok{background:var(--ok)}button.bad{background:var(--bad)}
button:disabled{opacity:.6;cursor:wait}.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.chip{display:inline-block;padding:4px 10px;border-radius:999px;background:var(--chip);font-size:13px;margin:3px 4px 3px 0;cursor:pointer;color:var(--text)}
.chk{display:inline-flex;align-items:center;gap:6px;padding:6px 10px;border:1px solid var(--line);border-radius:8px;margin:3px 4px 3px 0;font-size:14px;color:var(--text)}
.chk input{width:auto}.pill{font-size:12px;padding:2px 8px;border-radius:999px;background:var(--chip);color:var(--muted)}
.pill.ok{color:var(--ok)}.pill.warn{color:var(--warn)}.pill.bad{color:var(--bad)}
.warnbox{border-left:3px solid var(--warn);padding:6px 10px;background:var(--chip);border-radius:6px;font-size:13px;margin:8px 0}
.badbox{border-left:3px solid var(--bad);padding:6px 10px;background:var(--chip);border-radius:6px;font-size:13px;margin:8px 0}
svg text{fill:var(--muted);font-size:11px}.flash{padding:10px 14px;border-radius:8px;background:var(--chip);margin-bottom:12px}
/* ---- 2026 refresh: same classes, calmer and clearer ---- */
:root{--radius:14px;--ring:0 0 0 3px color-mix(in srgb,var(--accent) 25%,transparent)}
body{font:15px/1.55 Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased}
h1{font-size:24px;font-weight:750;letter-spacing:-.01em}h2{font-size:17px;font-weight:700}
.card{border-radius:var(--radius);padding:18px 20px;box-shadow:0 1px 2px rgba(16,24,40,.05),0 1px 1px rgba(16,24,40,.03)}
input:focus,select:focus,textarea:focus{outline:0;border-color:var(--accent);box-shadow:var(--ring)}
button,.btn{font-weight:600;border-radius:10px;padding:9px 16px;transition:filter .12s,transform .06s}
button:hover,.btn:hover{filter:brightness(1.06);text-decoration:none}button:active,.btn:active{transform:translateY(1px)}
.btn.big,button.big{padding:12px 22px;font-size:15px}
tr:hover td{background:color-mix(in srgb,var(--chip) 60%,transparent)}
.pill{font-weight:600;padding:3px 10px}
.pill.ok{background:color-mix(in srgb,var(--ok) 14%,transparent)}
.pill.warn{background:color-mix(in srgb,var(--warn) 16%,transparent)}
.pill.bad{background:color-mix(in srgb,var(--bad) 14%,transparent)}
.chk{border-radius:10px;padding:7px 12px;background:var(--panel);transition:border-color .1s}
.chk:has(input:checked){border-color:var(--accent);background:color-mix(in srgb,var(--accent) 8%,var(--panel))}
.empty{padding:28px;text-align:center;color:var(--muted);border:1px dashed var(--line);border-radius:var(--radius)}
"""


SIDEBAR_STYLE = """
.shell{display:grid;grid-template-columns:248px minmax(0,1fr);gap:0;max-width:1180px;margin:auto}
.shell>main{margin:0;align-self:start;width:100%;box-sizing:border-box}
#sidebar{display:block;border-right:1px solid var(--line);background:var(--panel);padding:12px 8px;
         position:sticky;top:48px;align-self:start;max-height:calc(100vh - 48px);overflow-y:auto}
#sidebar ul{list-style:none;margin:2px 0 8px;padding:0}
#sidebar a,#sidebar .planned{display:flex;align-items:center;justify-content:space-between;gap:6px;
         padding:6px 10px;border-radius:8px;color:var(--muted);font-size:14px;text-decoration:none}
#sidebar a:hover{background:var(--chip);color:var(--text);text-decoration:none}
#sidebar a.on{background:var(--chip);color:var(--text);font-weight:600}
#sidebar a[aria-current=page]{box-shadow:inset 2px 0 0 var(--accent)}
#sidebar .planned{color:var(--muted);opacity:.7;cursor:default}
#sidebar .pill{font-size:11px;white-space:nowrap;flex:none}
#sidebar details.g{display:block}
#sidebar a > span:first-child,#sidebar .planned > span:first-child{min-width:0;overflow-wrap:anywhere}
details.g > summary{cursor:pointer;list-style:none;padding:6px 10px;font-size:12px;
         text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
details.g > summary::-webkit-details-marker{display:none}
.navtoggle,.menubtn{display:none}
.whoami{border-top:1px solid var(--line);margin-top:10px;padding:10px;font-size:13px}
.whoami form{margin:6px 0 0}
@media (max-width:899px){
  .shell{grid-template-columns:minmax(0,1fr)}
  .menubtn{display:inline-block;margin-left:auto;padding:6px 10px;border-radius:8px;
           background:var(--chip);color:var(--text);font-size:14px;cursor:pointer}
  #sidebar{display:none;border-right:0;position:static;max-height:none}
  .navtoggle:checked ~ .shell #sidebar{display:block}
}
"""

#: Written by the inline listener below, read by auth._nav_collapsed. A session cookie, so the
#: collapsed set lives exactly as long as the browser session.
COLLAPSE_SCRIPT = """<script>
(()=>{const q=()=>[...document.querySelectorAll("#sidebar details[data-g]")];
q().forEach(d=>d.addEventListener("toggle",()=>{
  document.cookie="vq_nav="+encodeURIComponent(q().filter(x=>!x.open).map(x=>x.dataset.g).join("."))
    +";path=/;samesite=lax";}));})();
</script>"""


def _render_item(item, active_key: str) -> str:
    """One sidebar row. A declared product is text, never a link (R2.10)."""
    marker = f' <span class=pill>{esc(item.marker)}</span>' if item.marker else ""
    badge = f' <span class=badge>{item.badge}</span>' if item.badge else ""
    tip = f' title="{esc(item.title)}"' if item.title else ""
    if item.href is None:
        return f"<li><span class=planned{tip}>{esc(item.label)}{marker}</span></li>"
    current = ' aria-current="page"' if item.key == active_key else ""
    on = "on" if item.key == active_key else ""
    return (
        f'<li><a href="{esc(item.href)}" class="{on}"{current}{tip}>'
        f"{esc(item.label)}{badge}{marker}</a></li>"
    )


def admin_page(title: str, body: str, active: str = "", pending: int | None = None) -> str:
    """Unchanged signature. Renders the left sidebar instead of the horizontal top nav.

    The request path and the collapse cookie arrive through the contextvar that require_role
    sets, so none of the twelve existing call sites had to change.
    """
    from .auth import current_user, request_ctx

    user = current_user()
    role = user["role"] if user else ""
    ctx = request_ctx()
    path = ctx.path if ctx else ""
    collapsed = ctx.nav_collapsed if ctx else frozenset()

    # The content workspace: every content page belongs to one stage of one workflow, so it
    # shows the stage bar and its stage's tabs, and the sidebar lights the stage. Pages keep
    # passing their old `active` keys; the mapping lives in workspace, not in twelve modules.
    from . import workspace
    from .auth import ROLE_RANK

    found = workspace.locate(path) if path else None
    if found:
        active = found[0].key
        body = workspace.bar(path, ROLE_RANK.get(role, 0)) + body
    else:
        active = workspace.LEGACY_ACTIVE.get(active, active)
    # The badge counts everything in the one Review inbox, whichever page is rendering.
    pending = None

    groups, active_key = nav.build_nav(
        role, path=path, active=active, pending=pending, collapsed=collapsed
    )

    rendered = []
    for group in groups:
        rows = "".join(_render_item(i, active_key) for i in group.items)
        openness = "" if group.collapsed else " open"
        rendered.append(
            f'<details class=g data-g="{esc(group.name)}"{openness}>'
            f"<summary>{esc(group.name)}</summary><ul>{rows}</ul></details>"
        )

    who = ""
    if user:
        who = (
            f'<div class=whoami>{_workspace_link(user)}'
            f'<a href="/account">{esc(user["name"])} · {esc(user["role"])}</a>'
            f'<form method=post action="/logout"><button class=ghost style="padding:5px 10px">'
            f"Sign out</button></form></div>"
        )

    return f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>{esc(title)} - VyomQuant Growth</title>
<style>{STYLE}{SIDEBAR_STYLE}{workspace.STYLE}</style></head><body>
<header><div class=bar><a class=brand href="/admin">Vyom<span>Quant</span> Growth</a>
<label for=navtoggle class=menubtn>Menu</label></div></header>
<input type=checkbox id=navtoggle class=navtoggle aria-label="Show navigation">
<div class=shell><nav id=sidebar aria-label="Main">{"".join(rendered)}{who}</nav>
<main>{body}</main></div>{COLLAPSE_SCRIPT}</body></html>"""

def _workspace_link(user) -> str:
    """The workspace the user is in, linking to the switcher. Never raises: a database hiccup
    costs the label, not the page."""
    try:
        from .orgs import org_name
        name = org_name(user.get("org_id") or 1)
    except Exception:  # noqa: BLE001
        return ""
    return (f'<a href="/admin/workspaces" title="Switch workspace" '
            f'style="display:block;margin-bottom:4px">&#9638; {esc(name)}</a>')


def esc(x) -> str:
    return html.escape("" if x is None else str(x))


def inr(x) -> str:
    try:
        v = float(x or 0)
    except (TypeError, ValueError):
        return "₹0"
    if v >= 1e7:
        return f"₹{v / 1e7:.2f} Cr"
    if v >= 1e5:
        return f"₹{v / 1e5:.2f} L"
    return f"₹{v:,.0f}"


def bar_chart(labels: list[str], values: list[float], height: int = 160, every: int = 5) -> str:
    """Responsive SVG column chart. `every` controls how often x labels are drawn."""
    n = max(len(values), 1)
    vmax = max(values + [1])
    w, top, bottom = 600, 10, 22
    bw = w / n
    bars, ticks = [], []
    for i, v in enumerate(values):
        h = (height - top - bottom) * v / vmax
        x = i * bw + bw * 0.15
        y = height - bottom - h
        bars.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw * 0.7:.1f}" height="{h:.1f}" rx="2" fill="var(--accent)">'
                    f'<title>{esc(labels[i])}: {v:g}</title></rect>')
        if i % every == 0 or i == n - 1:
            ticks.append(f'<text x="{i * bw + bw / 2:.1f}" y="{height - 6}" text-anchor="middle">{esc(labels[i])}</text>')
    grid = f'<text x="2" y="{top + 8}">{vmax:g}</text><line x1="0" x2="{w}" y1="{height - bottom}" y2="{height - bottom}" stroke="var(--line)"/>'
    return f'<svg viewBox="0 0 {w} {height}" width="100%" role="img" preserveAspectRatio="none">{grid}{"".join(bars)}{"".join(ticks)}</svg>'


def funnel(steps: list[tuple[str, int]]) -> str:
    """Horizontal funnel: each step as a bar with count and conversion from the previous step."""
    first = max(steps[0][1], 1) if steps else 1
    rows, prev = [], None
    for label, v in steps:
        pct = 100 * v / first
        conv = f"{100 * v / prev:.0f}% of previous" if prev else ""
        rows.append(f"""<div style="margin:8px 0"><div class=row style="justify-content:space-between"><span>{esc(label)}</span>
<span><b>{v:,}</b> <span class=muted>{conv}</span></span></div>
<div style="height:10px;background:var(--chip);border-radius:6px;overflow:hidden">
<div style="width:{max(pct, 1 if v else 0):.1f}%;height:100%;background:var(--accent)"></div></div></div>""")
        prev = max(v, 1)
    return "".join(rows)


def progress(done: int, total: int) -> str:
    pct = 100 * done / total if total else 0
    return (f'<div style="height:10px;background:var(--chip);border-radius:6px;overflow:hidden">'
            f'<div style="width:{pct:.1f}%;height:100%;background:var(--ok)"></div></div>'
            f'<div class=muted style="margin-top:4px">{done} of {total} done ({pct:.0f}%)</div>')
