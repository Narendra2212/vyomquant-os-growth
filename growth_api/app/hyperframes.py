"""Motion-graphics scenes rendered with HyperFrames (HTML + GSAP -> MP4), on the media worker.

Why templates and not generated code. The storyboard stage asks Grok for a template name and a
few strings per scene (a headline, three bullets, a number and its label), never for HTML or
JavaScript. That keeps the model call small and cheap, keeps every frame on-brand, and means the
only text that reaches the screen is text that went through `compliance.check`. A model that
writes markup can also write a claim into a CSS `content:` rule where no check would look.

How a scene renders. `compose()` turns (template, props, seconds, size) into one standalone
HyperFrames composition: an `index.html` whose root carries `data-composition-id`,
`data-duration`, `data-width` and `data-height`, plus a paused GSAP timeline registered on
`window.__timelines`. `render()` writes that into a temporary project with a local copy of
GSAP (no CDN at render time) and runs `hyperframes render` with one Chrome worker, so a render
holds about 300 MB and never competes with itself. HyperFrames' own `--wait` makes a second
render on the same host queue behind the first.

Measured on a 2-vCPU host: a 4-second 1080p scene renders in about 4 seconds.

The worker image provides Node 22, the `hyperframes` CLI and GSAP under HYPERFRAMES_HOME, and a
headless Chrome. `available()` reports what is missing, the same contract as every probe in
`video.py`, and the storyboard engine falls back to a plain FFmpeg title card when it is.
"""
from __future__ import annotations

import glob
import html
import json
import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

#: Bumped whenever a template's look changes, so cached scene renders made with the old look
#: are not reused.
TEMPLATE_VERSION = "3"

HOME = Path(os.getenv("HYPERFRAMES_HOME", "/opt/hyperframes"))
RENDER_TIMEOUT = int(os.getenv("HYPERFRAMES_TIMEOUT_SECONDS", "900"))
FPS = int(os.getenv("VIDEO_FPS", "30"))


def _bin() -> str | None:
    configured = os.getenv("HYPERFRAMES_BIN", "").strip()
    for candidate in (configured, str(HOME / "node_modules" / ".bin" / "hyperframes"),
                      shutil.which("hyperframes") or ""):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def _gsap() -> Path | None:
    configured = os.getenv("HYPERFRAMES_GSAP", "").strip()
    for candidate in (configured, str(HOME / "node_modules" / "gsap" / "dist" / "gsap.min.js")):
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    return None


def headless_shell() -> str | None:
    """A Chrome HyperFrames can drive. Its own pinned download has no linux-arm64 build, so on
    the Graviton worker it is Playwright's arm64 headless shell, found here."""
    configured = os.getenv("PRODUCER_HEADLESS_SHELL_PATH", "").strip()
    if configured and Path(configured).is_file():
        return configured
    roots = [os.getenv("PLAYWRIGHT_BROWSERS_PATH", ""), "/ms-playwright", "/opt/pw-browsers",
             str(Path.home() / ".cache" / "ms-playwright")]
    patterns = ("chromium_headless_shell-*/chrome-*/headless_shell",
                "chromium_headless_shell-*/chrome-*/chrome-headless-shell")
    for root in filter(None, roots):
        for pattern in patterns:
            found = sorted(glob.glob(os.path.join(root, pattern)))
            if found:
                return found[-1]
    return None


def available() -> tuple[bool, str]:
    if not _bin():
        return False, ("The hyperframes CLI is not installed on this host (the media worker "
                       "image installs it under HYPERFRAMES_HOME).")
    if not _gsap():
        return False, "GSAP is not installed next to hyperframes (npm install gsap@3)."
    if not shutil.which("ffmpeg"):
        return False, "ffmpeg is not installed."
    shell = headless_shell()
    return True, f"ready ({'chrome ' + Path(shell).name if shell else 'bundled chrome'})"


def _env() -> dict:
    env = dict(os.environ)
    env.update({"HYPERFRAMES_NO_TELEMETRY": "1", "HYPERFRAMES_NO_UPDATE_CHECK": "1",
                "DO_NOT_TRACK": "1", "CI": "1"})
    shell = headless_shell()
    if shell:
        env["PRODUCER_HEADLESS_SHELL_PATH"] = shell
    return env


def render(markup: str, destination: Path, *, assets: dict[str, Path] | None = None) -> Path:
    """Render one composition to an MP4 at `destination`."""
    binary, gsap = _bin(), _gsap()
    if not binary or not gsap:
        raise RuntimeError(available()[1])
    with tempfile.TemporaryDirectory(prefix="hf-") as tmp:
        project = Path(tmp)
        (project / "index.html").write_text(markup, encoding="utf-8")
        shutil.copyfile(gsap, project / "gsap.min.js")
        for name, path in (assets or {}).items():
            shutil.copyfile(path, project / name)
        out = project / "out.mp4"
        cmd = [binary, "render", str(project), "-o", str(out), "-f", str(FPS), "-w", "1",
               "--quiet"]
        result = subprocess.run(cmd, cwd=project, env=_env(), capture_output=True, text=True,
                                timeout=RENDER_TIMEOUT)
        if result.returncode != 0 or not out.is_file() or out.stat().st_size == 0:
            tail = (result.stderr or result.stdout or "")[-1500:]
            raise RuntimeError(f"hyperframes render failed ({result.returncode}): {tail}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(out), destination)
    return destination


def screenshot(url: str, destination: Path, *, width: int = 1440, height: int = 2400) -> Path:
    """A full-height screenshot of a real product page, for the 'screen' scene."""
    shell = headless_shell() or shutil.which("chromium") or shutil.which("chromium-browser")
    if not shell:
        raise RuntimeError("No headless Chrome on this host to capture the product page.")
    cmd = [shell, "--headless", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
           "--disable-dev-shm-usage", f"--window-size={width},{height}",
           "--virtual-time-budget=8000", f"--screenshot={destination}", url]
    subprocess.run(cmd, capture_output=True, timeout=90)
    if not destination.is_file() or destination.stat().st_size < 2000:
        raise RuntimeError(f"Could not capture {url}.")
    return destination


# ---------------- templates ----------------

#: What the storyboard model may pick, with the props each takes. Shown to the model and used
#: to clean what it returns.
TEMPLATES: dict[str, dict] = {
    "title": {"label": "Title card", "visual": "motion",
              "fields": {"headline": 70, "subhead": 110},
              "use": "opening, a new section, or one key idea"},
    "bullets": {"label": "Bullet list", "visual": "motion",
                "fields": {"heading": 60, "items": [4, 70]},
                "use": "two to four parallel points"},
    "stat": {"label": "Big number", "visual": "motion",
             "fields": {"value": 14, "label": 70, "note": 90},
             "use": "a factual figure (a price, a count, a date) -- never a return or win rate"},
    "steps": {"label": "Steps", "visual": "motion",
              "fields": {"heading": 60, "items": [4, 60]},
              "use": "a how-to sequence"},
    "compare": {"label": "Side by side", "visual": "motion",
                "fields": {"left_title": 30, "left_items": [3, 50],
                           "right_title": 30, "right_items": [3, 50]},
                "use": "two approaches with their trade-offs"},
    "chart": {"label": "Bar chart (data)", "visual": "motion",
              "fields": {"title": 60, "labels": [6, 22], "values": [6, 14], "unit": 12,
                         "note": 90},
              "use": "compare up to 6 factual numbers (fees, counts, prices, durations) as "
                     "animated bars; values are plain numbers; never returns, profits or win "
                     "rates"},
    "quote": {"label": "Quote / key line", "visual": "motion",
              "fields": {"text": 160, "attribution": 50},
              "use": "one line worth pausing on"},
    "cta": {"label": "Call to action", "visual": "motion",
            "fields": {"headline": 60, "subhead": 90},
            "use": "the closing scene"},
    "screen": {"label": "Product screen", "visual": "screen",
               "fields": {"path": 120, "caption": 90},
               "use": "show the real product page at `path` (a path on the product site)"},
    "stock": {"label": "Stock footage", "visual": "stock",
              "fields": {"query": 60, "caption": 90},
              "use": "atmosphere; `query` is a 2-4 word stock video search"},
    "ai_video": {"label": "AI footage (self-hosted Wan 2.2)", "visual": "generated",
                 "fields": {"prompt": 300, "caption": 90},
                 "use": "cinematic b-roll generated on our GPU: `prompt` describes one shot "
                        "(subject, setting, camera move, lighting); no people, faces, text or "
                        "logos. Slow and costly: at most a few per video"},
}


def clean_props(template: str, props: dict | None) -> dict:
    """Keep only the fields the template takes, as strings (or lists of strings), trimmed to
    their limits."""
    spec = TEMPLATES.get(template, TEMPLATES["title"])["fields"]
    props = props if isinstance(props, dict) else {}
    out: dict = {}
    for name, limit in spec.items():
        value = props.get(name)
        if isinstance(limit, list):
            count, chars = limit
            items = value if isinstance(value, list) else (
                [x for x in str(value or "").split("\n")] if value else [])
            items = [" ".join(str(x).split())[:chars] for x in items if str(x).strip()]
            out[name] = items[:count]
        else:
            out[name] = " ".join(str(value or "").split())[:limit]
    return out


def props_text(props: dict) -> str:
    """All on-screen words of a scene, for the compliance check."""
    parts: list[str] = []
    for value in (props or {}).values():
        parts.extend(value if isinstance(value, list) else [value])
    return "\n".join(str(p) for p in parts if p)


def _hex(colour: str, fallback: str) -> str:
    raw = (colour or "").strip().lower().replace("0x", "").lstrip("#")
    return "#" + raw if len(raw) == 6 and all(c in "0123456789abcdef" for c in raw) else fallback


def compose(template: str, props: dict, seconds: float, size: tuple[int, int], *,
            primary: str = "0x0A1628", accent: str = "0x1E6FD9", text: str = "0xFFFFFF",
            brand_name: str = "VyomQuant", image: str = "", page_label: str = "",
            font: str = "Inter") -> str:
    """One standalone HyperFrames composition for a scene."""
    width, height = size
    seconds = max(1.0, round(float(seconds), 2))
    unit = min(width, height) / 1080          # 1.0 at 1080p, either orientation
    portrait = height > width
    bg, acc, fg = _hex(primary, "#0a1628"), _hex(accent, "#1e6fd9"), _hex(text, "#ffffff")
    e = lambda s: html.escape(str(s or ""))   # noqa: E731
    p = clean_props(template, props)
    body, script = _template_body(template, p, e, portrait, page_label, bool(image), seconds)

    css = f"""
html,body{{margin:0;background:{bg}}}
#root{{position:absolute;inset:0;overflow:hidden;font-family:"{e(font)}",Inter,sans-serif;
 color:{fg}}}
#bg{{position:absolute;inset:0;background:
 radial-gradient(circle at 20% 25%,{acc}55,transparent 45%),
 radial-gradient(circle at 85% 80%,{acc}33,transparent 50%),{bg}}}
#orb{{position:absolute;left:{int(width*0.55)}px;top:{int(height*0.1)}px;width:{int(520*unit)}px;
 height:{int(520*unit)}px;border-radius:50%;background:radial-gradient(circle,{acc}40,transparent 70%)}}
#grid{{position:absolute;inset:0;opacity:.10;background-image:
 linear-gradient({fg}22 1px,transparent 1px),linear-gradient(90deg,{fg}22 1px,transparent 1px);
 background-size:{int(60*unit)}px {int(60*unit)}px}}
.wrap{{position:absolute;left:{int((90 if portrait else 160)*unit)}px;
 right:{int((90 if portrait else 160)*unit)}px;top:{int((220 if portrait else 110)*unit)}px;
 bottom:{int((520 if portrait else 230)*unit)}px;display:flex;flex-direction:column;
 justify-content:center}}
.kicker{{font-size:{int(26*unit)}px;letter-spacing:.18em;text-transform:uppercase;color:{acc};
 font-weight:700;margin:0 0 {int(18*unit)}px}}
h1{{font-size:{int((84 if portrait else 92)*unit)}px;line-height:1.05;margin:0;font-weight:900}}
h2{{font-size:{int(60*unit)}px;line-height:1.1;margin:0 0 {int(36*unit)}px;font-weight:800}}
.sub{{font-size:{int(40*unit)}px;line-height:1.3;color:{fg}cc;margin-top:{int(28*unit)}px}}
.bar{{height:{int(8*unit)}px;width:{int(140*unit)}px;background:{acc};border-radius:9px;
 margin:{int(30*unit)}px 0}}
.item{{display:flex;gap:{int(24*unit)}px;align-items:center;font-size:{int(52*unit)}px;
 line-height:1.25;margin:0 0 {int(26*unit)}px}}
.dot{{flex:none;width:{int(54*unit)}px;height:{int(54*unit)}px;border-radius:50%;
 background:{acc};color:{fg};font-size:{int(28*unit)}px;font-weight:800;display:flex;
 align-items:center;justify-content:center}}
.stat{{font-size:{int(230*unit)}px;font-weight:900;line-height:1;color:{fg};
 text-shadow:0 0 {int(40*unit)}px {acc}}}
.cols{{display:flex;flex-direction:{'column' if portrait else 'row'};gap:{int(40*unit)}px}}
.col{{flex:1;background:{fg}0f;border:1px solid {fg}22;border-radius:{int(28*unit)}px;
 padding:{int(40*unit)}px}}
.col h3{{font-size:{int(46*unit)}px;margin:0 0 {int(24*unit)}px;color:{acc}}}
.col .item{{font-size:{int(36*unit)}px}}
.chart{{display:flex;flex-direction:column;gap:{int(22*unit)}px;margin:{int(10*unit)}px 0}}
.crow{{display:flex;align-items:center;gap:{int(20*unit)}px;font-size:{int(36*unit)}px}}
.clab{{flex:0 0 {int((240 if portrait else 340)*unit)}px;color:{fg}dd}}
.ctrack{{flex:1;height:{int(46*unit)}px;background:{fg}12;border-radius:{int(10*unit)}px;
 overflow:hidden}}
.cbar{{height:100%;background:linear-gradient(90deg,{acc},{acc}aa);border-radius:{int(10*unit)}px}}
.cval{{flex:0 0 {int(170*unit)}px;font-weight:800;text-align:right}}
.quote{{font-size:{int(68*unit)}px;line-height:1.2;font-weight:800}}
.mark{{font-size:{int(200*unit)}px;line-height:.6;color:{acc};font-weight:900}}
.brand{{position:absolute;left:{int(60*unit)}px;top:{int(50*unit)}px;font-size:{int(30*unit)}px;
 font-weight:800;letter-spacing:.04em;opacity:.85}}
.frame{{position:absolute;left:{int((60 if portrait else 200)*unit)}px;
 right:{int((60 if portrait else 200)*unit)}px;top:{int((230 if portrait else 110)*unit)}px;
 bottom:{int((560 if portrait else 250)*unit)}px;border-radius:{int(22*unit)}px;overflow:hidden;
 background:#fff;box-shadow:0 {int(30*unit)}px {int(80*unit)}px #0008}}
.chrome{{height:{int(56*unit)}px;background:#e9edf3;display:flex;align-items:center;
 gap:{int(10*unit)}px;padding:0 {int(20*unit)}px}}
.chrome i{{width:{int(16*unit)}px;height:{int(16*unit)}px;border-radius:50%;background:#c5ccd6}}
.url{{margin-left:{int(20*unit)}px;flex:1;height:{int(34*unit)}px;border-radius:{int(17*unit)}px;
 background:#fff;color:#475569;font-size:{int(20*unit)}px;display:flex;align-items:center;
 padding:0 {int(18*unit)}px}}
.viewport{{position:absolute;top:{int(56*unit)}px;left:0;right:0;bottom:0;overflow:hidden}}
#shot{{width:100%;display:block}}
.caption{{position:absolute;left:{int(80*unit)}px;right:{int(80*unit)}px;
 bottom:{int((380 if portrait else 120)*unit)}px;text-align:center;font-size:{int(44*unit)}px;
 font-weight:800}}
"""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><script src="gsap.min.js"></script>
<style>{css}</style></head>
<body><div id="root" data-composition-id="main" data-start="0" data-duration="{seconds}"
 data-width="{width}" data-height="{height}">
<div id="bgclip" class="clip" data-start="0" data-duration="{seconds}" data-track-index="0"
 style="position:absolute;inset:0"><div id="bg"></div><div id="orb"></div><div id="grid"></div></div>
<div id="fg" class="clip" data-start="0" data-duration="{seconds}" data-track-index="1"
 style="position:absolute;inset:0"><div class="brand">{e(brand_name)}</div>{body}</div>
</div>
<script>
const tl = gsap.timeline({{paused:true}});
{script}
// Leave the scene as smoothly as it arrived: the content eases out before the cut.
tl.to("#fg",{{opacity:0,y:{int(-24*unit)},duration:0.32,ease:"power2.in"}},{max(0.5, seconds - 0.34):.2f});
window.__timelines = window.__timelines || {{}};
window.__timelines.main = tl;
</script></body></html>"""


def _stagger(selector: str, at: float = 0.35, step: float = 0.18) -> str:
    return (f'tl.fromTo("{selector}",{{opacity:0,y:30}},{{opacity:1,y:0,duration:0.5,'
            f'ease:"power3.out",stagger:{step}}},{at});')


def _template_body(template: str, p: dict, e, portrait: bool, page_label: str,
                   has_image: bool, seconds: float = 4.0) -> tuple[str, str]:
    if template == "bullets" or template == "steps":
        items = "".join(
            f'<div class="item a"><div class="dot">{i + 1 if template == "steps" else "•"}'
            f'</div><div>{e(t)}</div></div>' for i, t in enumerate(p.get("items") or []))
        return (f'<div class="wrap"><h2 class="a">{e(p.get("heading"))}</h2>{items}</div>',
                _stagger(".a", 0.25, 0.28))
    if template == "stat":
        return (f'<div class="wrap"><div class="kicker a">{e(p.get("label"))}</div>'
                f'<div class="stat a">{e(p.get("value"))}</div><div class="bar a"></div>'
                f'<div class="sub a">{e(p.get("note"))}</div></div>',
                _stagger(".a", 0.2, 0.22))
    if template == "compare":
        def col(title, items):
            rows = "".join(f'<div class="item"><div>{e(t)}</div></div>' for t in items or [])
            return f'<div class="col a"><h3>{e(title)}</h3>{rows}</div>'
        return (f'<div class="wrap"><div class="cols">{col(p.get("left_title"), p.get("left_items"))}'
                f'{col(p.get("right_title"), p.get("right_items"))}</div></div>',
                _stagger(".a", 0.3, 0.4))
    if template == "chart":
        labels, values = p.get("labels") or [], p.get("values") or []
        nums = []
        for raw in values:
            try:
                nums.append(float(str(raw).replace(",", "").strip().rstrip("%")))
            except ValueError:
                nums.append(0.0)
        pairs = list(zip(labels, nums))[:6]
        top = max([abs(n) for _, n in pairs] or [1]) or 1
        unit = e(p.get("unit"))
        bars = "".join(
            f'<div class="crow"><div class="clab">{e(label)}</div><div class="ctrack">'
            f'<div class="cbar" style="width:{max(2, abs(n) / top * 100):.1f}%"></div></div>'
            f'<div class="cval">{n:g}{unit}</div></div>' for label, n in pairs)
        return (f'<div class="wrap"><h2 class="a">{e(p.get("title"))}</h2>'
                f'<div class="chart">{bars}</div><div class="sub a">{e(p.get("note"))}</div>'
                f'</div>',
                _stagger(".a", 0.15, 0.2) +
                'tl.fromTo(".cbar",{scaleX:0},{scaleX:1,duration:0.9,ease:"power3.out",'
                'stagger:0.15,transformOrigin:"left center"},0.5);'
                'tl.fromTo(".cval",{opacity:0},{opacity:1,duration:0.4,stagger:0.15},0.9);')
    if template == "quote":
        return (f'<div class="wrap"><div class="mark a">&ldquo;</div>'
                f'<div class="quote a">{e(p.get("text"))}</div>'
                f'<div class="sub a">{e(p.get("attribution"))}</div></div>',
                _stagger(".a", 0.2, 0.3))
    if template == "screen" and has_image:
        script = ('tl.fromTo(".frame",{opacity:0,y:40},{opacity:1,y:0,duration:0.6,'
                  'ease:"power3.out"},0.1);'
                  'tl.fromTo(".caption",{opacity:0},{opacity:1,duration:0.5},0.5);'
                  f'tl.fromTo("#shot",{{yPercent:0}},{{yPercent:-45,duration:{max(1.0, seconds - 1.2):.2f},'
                  'ease:"power1.inOut"},0.8);')
        return (f'<div class="frame"><div class="chrome"><i></i><i></i><i></i>'
                f'<div class="url">{e(page_label)}</div></div><div class="viewport">'
                f'<img id="shot" src="page.png"></div></div>'
                f'<div class="caption">{e(p.get("caption"))}</div>', script)
    if template == "cta":
        return (f'<div class="wrap" style="text-align:center">'
                f'<h1 class="a">{e(p.get("headline"))}</h1><div class="bar a" '
                f'style="margin:30px auto"></div><div class="sub a">{e(p.get("subhead"))}</div>'
                f'</div>', _stagger(".a", 0.2, 0.25))
    # title, and the fallback for screen/stock without media
    headline = p.get("headline") or p.get("caption") or ""
    sub = p.get("subhead") or ""
    return (f'<div class="wrap">'
            f'<div class="bar a"></div><h1 class="a">{e(headline)}</h1>'
            f'<div class="sub a">{e(sub)}</div></div>', _stagger(".a", 0.2, 0.25))


def preview_json() -> str:
    """The template catalogue as the storyboard prompt shows it."""
    return json.dumps({name: {"use": t["use"], "props": {
        k: (f"list of up to {v[0]} short strings" if isinstance(v, list) else f"<= {v} chars")
        for k, v in t["fields"].items()}} for name, t in TEMPLATES.items()}, indent=1)
