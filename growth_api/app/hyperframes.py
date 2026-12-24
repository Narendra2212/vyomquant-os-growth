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
TEMPLATE_VERSION = "6"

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
              "fields": {"headline": 70, "emphasis": 70, "subhead": 110},
              "use": "opening, a new section, or one key idea; `emphasis` is an optional "
                     "second line revealed a beat later in the warning colour (the twist: "
                     "'14 days won't prove an edge.' / 'It will break a fragile one.')"},
    "line": {"label": "Line chart that draws itself", "visual": "motion",
             "fields": {"title": 60, "emphasis": 60, "values": [24, 10], "event_at": 3,
                        "event_label": 24, "threshold": 10, "threshold_label": 30,
                        "end_label": 24, "note": 90},
             "use": "explain a concept over time (drawdown, a volatility spike, a stop-loss "
                    "level): `values` are 8-24 plain numbers forming the shape; `event_at` is "
                    "the 0-based index of one point to flag (drawn in the warning colour, "
                     "labelled `event_label`, e.g. 'vol spike'); `threshold` draws a dashed "
                    "level labelled `threshold_label` (e.g. 'your risk limit'); `end_label` "
                    "marks the last point (e.g. 'rule applies'). Always shown as "
                    "illustrative. Never a return, profit or equity-growth story"},
    "candles": {"label": "Candlestick chart", "visual": "motion",
                "fields": {"title": 60, "emphasis": 60, "pattern": 12, "indicator": 6,
                           "marker_label": 30, "note": 90},
                "use": "any scene about price action, a strategy, an entry or exit, a signal "
                       "or an indicator: candles build one by one. `pattern` is one of uptrend, "
                       "downtrend, range, breakout, pullback, volatile; `indicator` is ema, "
                       "rsi or none (a line over the candles, or an RSI panel under them); "
                       "`marker_label` flags one candle (e.g. 'RSI crosses 30: rule fires', "
                       "'stop-loss hit'). The data is a drawn shape, always shown as "
                       "illustrative; never a profit or performance claim"},
    "flow": {"label": "Strategy flow (blocks)", "visual": "motion",
             "fields": {"title": 60, "steps": [6, 22], "note": 90},
             "use": "how a rule-based strategy is wired, the way the VyomQuant builder works: "
                    "2-6 blocks connected in order (e.g. Market feed, RSI(14), RSI < 30, "
                    "Order size 2%, Paper order) that light up one after another"},
    "tiles": {"label": "Counter tiles", "visual": "motion",
              "fields": {"title": 60, "emphasis": 60, "count": 3, "highlight": [6, 3],
                         "label": 30, "note": 90},
              "use": "a count that builds up one by one (days, trades, steps, rules): "
                     "`count` tiles numbered 1..count (max 30) appear in sequence; "
                     "`highlight` lists tile numbers to flag in the warning colour (e.g. the "
                     "two losing days)"},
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
    "promo": {"label": "VyomQuant advertisement", "visual": "motion", "internal": True,
              "fields": {"headline": 60, "subhead": 140, "items": [3, 48], "cta": 60},
              "use": "the dedicated advertisement scene of a news video; built from the "
                     "approved brief, never chosen by the model"},
    "screen": {"label": "Product screen", "visual": "screen",
               "fields": {"path": 120, "caption": 90},
               "use": "show the real product page at `path` (a path on the product site)"},
    "stock": {"label": "Stock footage", "visual": "stock",
              "fields": {"query": 60, "caption": 90},
              "use": "real footage for atmosphere; `query` is a 2-4 word stock video search "
                     "that is about markets and trading (e.g. 'stock market monitor', "
                     "'trading desk night', 'financial district dusk', 'candlestick screen'), "
                     "never generic tech, plexus networks or office buildings"},
    "ai_video": {"label": "AI footage (self-hosted Wan 2.2)", "visual": "generated",
                 "fields": {"prompt": 300, "caption": 90},
                 "use": "cinematic b-roll generated on our GPU: `prompt` describes one shot "
                        "(subject, setting, camera move, lighting) in the world of markets: a "
                        "dark trading room lit by rows of out-of-focus monitors, a financial "
                        "district at dusk, a quiet desk with a glowing laptop at night, server "
                        "racks with blinking lights, abstract flowing light bars in green and "
                        "red. No people, faces, readable text, logos, UI or charts (the chart "
                        "scenes draw those). Slow and costly: at most a few per video"},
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
            font: str = "Inter", alert: str = "0xFF7A6B", warn: str = "0xFBBF24") -> str:
    """One standalone HyperFrames composition for a scene. `alert` flags what goes wrong (a
    spike, a losing day); `warn` marks notes and rules (illustrative tags, 'rule applies')."""
    width, height = size
    seconds = max(1.0, round(float(seconds), 2))
    unit = min(width, height) / 1080          # 1.0 at 1080p, either orientation
    portrait = height > width
    bg, acc, fg = _hex(primary, "#0a1628"), _hex(accent, "#1e6fd9"), _hex(text, "#ffffff")
    red, amber = _hex(alert, "#ff7a6b"), _hex(warn, "#fbbf24")
    e = lambda s: html.escape(str(s or ""))   # noqa: E731
    # The end card is built by the render stage (QR, address, disclaimer), never by the model,
    # so its props are not a template's fields.
    p = dict(props or {}) if template == "endcard" else clean_props(template, props)
    ctx = {"w": width, "h": height, "unit": unit, "bg": bg, "acc": acc, "fg": fg, "red": red,
           "amber": amber}
    body, script = _template_body(template, p, e, portrait, page_label, bool(image), seconds,
                                  ctx)

    css = f"""
html,body{{margin:0;background:{bg}}}
#root{{position:absolute;inset:0;overflow:hidden;font-family:"{e(font)}",Inter,sans-serif;
 color:{fg}}}
#bg{{position:absolute;inset:0;background:
 radial-gradient(circle at 20% 22%,{acc}2b,transparent 48%),
 radial-gradient(circle at 85% 82%,{acc}1c,transparent 52%),{bg}}}
#orb{{position:absolute;left:{int(width*0.55)}px;top:{int(height*0.1)}px;width:{int(520*unit)}px;
 height:{int(520*unit)}px;border-radius:50%;background:radial-gradient(circle,{acc}1f,transparent 70%)}}
#grid{{position:absolute;inset:0;opacity:.05;background-image:
 linear-gradient({fg}22 1px,transparent 1px),linear-gradient(90deg,{fg}22 1px,transparent 1px);
 background-size:{int(60*unit)}px {int(60*unit)}px}}
.wrap{{position:absolute;left:{int((90 if portrait else 160)*unit)}px;
 right:{int((90 if portrait else 160)*unit)}px;top:{int((220 if portrait else 110)*unit)}px;
 bottom:{int((520 if portrait else 230)*unit)}px;display:flex;flex-direction:column;
 justify-content:center}}
.kicker{{font-size:{int(26*unit)}px;letter-spacing:.18em;text-transform:uppercase;color:{acc};
 font-weight:700;margin:0 0 {int(18*unit)}px}}
h1{{font-size:{int((84 if portrait else 92)*unit)}px;line-height:1.05;margin:0;font-weight:900;
 text-wrap:balance}}
h1 span,h2,.quote,.sub,.vnote,.disc{{text-wrap:balance}}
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
.emph{{color:{red}}}
.top{{position:absolute;left:{int((70 if portrait else 160)*unit)}px;
 right:{int((70 if portrait else 160)*unit)}px;top:{int((190 if portrait else 90)*unit)}px;
 text-align:center}}
.top h1{{font-size:{int((80 if portrait else 76)*unit)}px;line-height:1.12;letter-spacing:-.01em}}
.top .kicker{{margin-bottom:{int(22*unit)}px}}
.viz{{position:absolute;left:{int((60 if portrait else 200)*unit)}px;
 right:{int((60 if portrait else 200)*unit)}px;top:{int((640 if portrait else 380)*unit)}px}}
.tag{{font-size:{int(26*unit)}px;color:{amber};text-align:center;margin-top:{int(18*unit)}px;
 font-weight:600}}
.vnote{{font-size:{int(34*unit)}px;line-height:1.3;color:{fg}cc;text-align:center;
 margin-top:{int(16*unit)}px}}
.tiles{{display:grid;gap:{int(16*unit)}px;justify-content:center}}
.tile{{border-radius:{int(14*unit)}px;border:{max(2, int(3*unit))}px solid {acc}aa;
 background:{acc}1f;display:flex;align-items:center;justify-content:center;font-weight:800;
 color:{fg}}}
.tile.hit{{border-color:{red};background:{red}33}}
.qrbox{{background:#fff;border-radius:{int(28*unit)}px;box-shadow:0 {int(24*unit)}px
 {int(70*unit)}px #0009;margin:0 auto}}
.qrbox svg{{display:block;width:100%;height:auto}}
.site{{font-size:{int(50*unit)}px;font-weight:850;text-align:center;margin-top:{int(26*unit)}px;
 letter-spacing:.01em}}
.go{{color:{acc}}}
.disc{{font-size:{int(36*unit)}px;line-height:1.4;color:{fg}d9;text-align:center;
 font-weight:600}}
.disc:before{{content:"";display:block;width:{int(90*unit)}px;height:{int(7*unit)}px;
 background:{amber};border-radius:4px;margin:0 auto {int(22*unit)}px}}
"""
    # Leave the scene as smoothly as it arrived: the content eases out before the cut. The end
    # card is the last frame of the film and holds.
    exit_js = "" if template == "endcard" else (
        f'tl.to("#fg",{{opacity:0,y:{int(-24 * unit)},duration:0.32,ease:"power2.in"}},'
        f'{max(0.5, seconds - 0.34):.2f});')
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
{exit_js}
window.__timelines = window.__timelines || {{}};
window.__timelines.main = tl;
</script></body></html>"""


#: Calm by default: elements settle in over ~0.9 s and follow each other at a reading pace.
#: VIDEO_MOTION_PACE scales both (1.0 calm, 0.7 brisk).
MOTION_PACE = float(os.getenv("VIDEO_MOTION_PACE", "1.0"))


def _stagger(selector: str, at: float = 0.35, step: float = 0.18) -> str:
    dur, step = 0.9 * MOTION_PACE, step * 1.5 * MOTION_PACE
    return (f'tl.fromTo("{selector}",{{opacity:0,y:24}},{{opacity:1,y:0,duration:{dur:.2f},'
            f'ease:"power2.out",stagger:{step:.2f}}},{at});')


def _num(raw) -> float | None:
    try:
        return float(str(raw).replace(",", "").strip().rstrip("%"))
    except ValueError:
        return None


def _headline(p: dict, e, key: str = "title", kicker: str = "") -> str:
    """The centred headline at the top of a data scene, with the optional twist line."""
    emph = p.get("emphasis") or ""
    return (f'<div class="top">' + (f'<div class="kicker a">{e(kicker)}</div>' if kicker else "")
            + f'<h1><span class="a" style="display:block">{e(p.get(key))}</span>'
            + (f'<span class="emph" style="display:block">{e(emph)}</span>' if emph else "")
            + "</h1></div>")


def _emph_js(seconds: float) -> str:
    """The twist line lands a beat after the headline, while the visual is still building."""
    return (f'tl.fromTo(".emph",{{opacity:0,y:24}},{{opacity:1,y:0,duration:0.5,'
            f'ease:"power3.out"}},{max(0.9, seconds * 0.32):.2f});')


def _line_scene(p: dict, e, portrait: bool, seconds: float, ctx: dict) -> tuple[str, str]:
    """A line that draws itself left to right, one flagged point, an optional dashed level.

    Values are a shape, not data: the chart always says so (`tag`), and the storyboard prompt
    forbids return or equity-growth stories."""
    vals = [v for v in (_num(x) for x in (p.get("values") or [])) if v is not None][:24]
    if len(vals) < 2:
        vals = [3, 4, 3.6, 5, 4.4, 6, 5.5, 7]
    u = ctx["unit"]
    vw = int(ctx["w"] - 2 * (60 if portrait else 200) * u)
    vh = int((560 if portrait else 400) * u)
    pad_x, pad_y = int(30 * u), int(60 * u)
    thr = _num(p.get("threshold")) if str(p.get("threshold") or "").strip() else None
    lo, hi = min(vals + ([thr] if thr is not None else [])), \
        max(vals + ([thr] if thr is not None else []))
    span = (hi - lo) or 1.0
    lo, hi = lo - span * 0.12, hi + span * 0.12

    def xy(i: int, v: float) -> tuple[float, float]:
        x = pad_x + i * (vw - 2 * pad_x) / (len(vals) - 1)
        y = pad_y + (hi - v) / (hi - lo) * (vh - 2 * pad_y)
        return round(x, 1), round(y, 1)

    pts = [xy(i, v) for i, v in enumerate(vals)]
    length = sum(((pts[i + 1][0] - pts[i][0]) ** 2 + (pts[i + 1][1] - pts[i][1]) ** 2) ** 0.5
                 for i in range(len(pts) - 1)) + 2
    poly = " ".join(f"{x},{y}" for x, y in pts)
    sw = max(4, int(7 * u))
    draw_at, draw_for = 0.45, max(1.2, seconds * 0.55)
    parts = [f'<svg id="lc" width="{vw}" height="{vh}" viewBox="0 0 {vw} {vh}" '
             f'xmlns="http://www.w3.org/2000/svg" style="overflow:visible">']
    js = []
    if thr is not None:
        ty = xy(0, thr)[1]
        parts.append(f'<g id="thr"><line x1="0" y1="{ty}" x2="{vw}" y2="{ty}" '
                     f'stroke="{ctx["red"]}" stroke-opacity=".75" stroke-width="{max(2, int(3 * u))}" '
                     f'stroke-dasharray="{int(14 * u)} {int(10 * u)}"/>'
                     # Right-aligned unless the line's own end label sits there.
                     f'<text x="{0 if p.get("end_label") else vw}" y="{ty + int(40 * u)}" '
                     f'text-anchor="{"start" if p.get("end_label") else "end"}" '
                     f'fill="{ctx["red"]}" '
                     f'font-size="{int(28 * u)}" font-weight="700">{e(p.get("threshold_label"))}'
                     f'</text></g>')
        js.append('tl.fromTo("#thr",{opacity:0},{opacity:1,duration:0.5},0.3);')
    k = None
    try:
        k = int(str(p.get("event_at") or "").strip())
    except ValueError:
        k = None
    if k is not None and 1 <= k < len(pts):
        x0, x1 = pts[k - 1][0], pts[k][0]
        bw = max(int(40 * u), (x1 - x0) * 1.2)
        parts.append(f'<g id="ev"><rect x="{x1 - bw * 0.75}" y="0" width="{bw}" height="{vh}" '
                     f'fill="{ctx["red"]}" fill-opacity=".14"/><text x="{x1 - bw * 0.25}" '
                     f'y="{-int(14 * u)}" text-anchor="middle" fill="{ctx["red"]}" '
                     f'font-size="{int(28 * u)}" font-weight="700">{e(p.get("event_label"))}'
                     f'</text></g>')
    parts.append(f'<polyline id="ln" points="{poly}" fill="none" stroke="{ctx["acc"]}" '
                 f'stroke-width="{sw}" stroke-linecap="round" stroke-linejoin="round" '
                 f'stroke-dasharray="{length:.0f}" stroke-dashoffset="{length:.0f}"/>')
    if k is not None and 1 <= k < len(pts):
        (ax, ay), (bx, by) = pts[k - 1], pts[k]
        seg = ((bx - ax) ** 2 + (by - ay) ** 2) ** 0.5 + 2
        parts.append(f'<line id="evl" x1="{ax}" y1="{ay}" x2="{bx}" y2="{by}" '
                     f'stroke="{ctx["red"]}" stroke-width="{sw}" stroke-linecap="round" '
                     f'stroke-dasharray="{seg:.0f}" stroke-dashoffset="{seg:.0f}"/>')
        at = draw_at + draw_for * (k - 1) / (len(pts) - 1)
        js.append(f'tl.fromTo("#ev",{{opacity:0}},{{opacity:1,duration:0.35}},{at:.2f});')
        js.append(f'tl.to("#evl",{{strokeDashoffset:0,duration:{draw_for / (len(pts) - 1):.2f},'
                  f'ease:"none"}},{at:.2f});')
    dots = "".join(f'<circle class="pt" cx="{x}" cy="{y}" r="{max(5, int(8 * u))}" '
                   f'fill="{ctx["red"] if k is not None and i == k else ctx["acc"]}"/>'
                   for i, (x, y) in enumerate(pts) if len(pts) <= 14)
    parts.append(dots)
    if p.get("end_label"):
        lx, ly = pts[-1]
        parts.append(f'<text id="endl" x="{lx - int(12 * u)}" y="{ly - int(46 * u)}" '
                     f'text-anchor="end" '
                     f'fill="{ctx["amber"]}" font-size="{int(30 * u)}" font-weight="800">'
                     f'{e(p.get("end_label"))}</text>')
        js.append(f'tl.fromTo("#endl",{{opacity:0}},{{opacity:1,duration:0.4}},'
                  f'{draw_at + draw_for:.2f});')
    parts.append("</svg>")
    js.insert(0, f'tl.to("#ln",{{strokeDashoffset:0,duration:{draw_for:.2f},ease:"none"}},'
                 f'{draw_at:.2f});')
    if dots:
        js.append(f'tl.fromTo(".pt",{{opacity:0,scale:0,transformOrigin:"center"}},'
                  f'{{opacity:1,scale:1,duration:0.2,stagger:{draw_for / (len(pts) - 1):.3f}}},'
                  f'{draw_at:.2f});')
    note = (f'<div class="vnote a">{e(p.get("note"))}</div>' if p.get("note") else "")
    body = (_headline(p, e) + f'<div class="viz">{"".join(parts)}'
            f'<div class="tag">illustrative, not real data</div>{note}</div>')
    return body, (_stagger(".a", 0.15, 0.2) + _emph_js(seconds) + "".join(js))


def candle_series(pattern: str, n: int, seed: int = 7) -> list[tuple[float, float, float, float]]:
    """(open, high, low, close) for `n` candles shaped like `pattern`. Deterministic (seeded),
    so a scene renders the same every time and its cache key holds."""
    import random

    rnd = random.Random(f"{pattern}:{n}:{seed}")
    drift = {"uptrend": 0.55, "downtrend": -0.55, "range": 0.0, "breakout": 0.0,
             "pullback": 0.6, "volatile": 0.0}.get(pattern, 0.2)
    vol = 2.4 if pattern == "volatile" else 1.0
    price, out = 100.0, []
    for i in range(n):
        d = drift
        if pattern == "breakout" and i > n * 0.65:
            d = 1.6
        if pattern == "pullback" and n * 0.5 < i < n * 0.75:
            d = -1.1
        if pattern == "range":
            d = (100 - price) * 0.25
        o = price
        c = o + d + rnd.gauss(0, 0.9 * vol)
        h = max(o, c) + abs(rnd.gauss(0, 0.6 * vol))
        lo = min(o, c) - abs(rnd.gauss(0, 0.6 * vol))
        out.append((o, h, lo, c))
        price = c
    return out


def _candles_scene(p: dict, e, portrait: bool, seconds: float, ctx: dict) -> tuple[str, str]:
    """Candles that build one by one, an optional EMA line or RSI panel, one flagged candle.
    Green/red follow trading convention; everything is tagged illustrative."""
    u = ctx["unit"]
    n = 22 if portrait else 34
    pattern = str(p.get("pattern") or "uptrend").strip().lower()
    data = candle_series(pattern, n)
    ind = str(p.get("indicator") or "ema").strip().lower()
    vw = int(ctx["w"] - 2 * (60 if portrait else 200) * u)
    ch = int((560 if portrait else 400) * u)
    vol_h = int(70 * u)
    rsi_h = int(150 * u) if ind == "rsi" else 0
    gap = int(18 * u)
    vh = ch + gap + vol_h + (gap + rsi_h if rsi_h else 0)
    lo = min(c[2] for c in data)
    hi = max(c[1] for c in data)
    span = (hi - lo) or 1
    slot = vw / n
    body_w = max(4, slot * 0.62)

    def y(v: float) -> float:
        return round(12 * u + (hi - v) / span * (ch - 24 * u), 1)

    up, down = "#22c55e", ctx["red"]
    parts = [f'<svg id="cs" width="{vw}" height="{vh}" viewBox="0 0 {vw} {vh}" '
             f'xmlns="http://www.w3.org/2000/svg" style="overflow:visible">']
    for gy in range(1, 4):  # faint price grid
        yy = round(ch * gy / 4, 1)
        parts.append(f'<line x1="0" y1="{yy}" x2="{vw}" y2="{yy}" stroke="{ctx["fg"]}" '
                     f'stroke-opacity=".07" stroke-width="1"/>')
    vols = [abs(c[3] - c[0]) + (c[1] - c[2]) * 0.6 for c in data]
    vmax = max(vols) or 1
    for i, (o, h, low, c) in enumerate(data):
        x = slot * i + slot / 2
        col = up if c >= o else down
        top, bot = y(max(o, c)), y(min(o, c))
        vb = vols[i] / vmax * vol_h
        parts.append(
            f'<g class="cd">'
            f'<line x1="{x:.1f}" y1="{y(h)}" x2="{x:.1f}" y2="{y(low)}" stroke="{col}" '
            f'stroke-width="{max(1.5, 2 * u):.1f}"/>'
            f'<rect x="{x - body_w / 2:.1f}" y="{top}" width="{body_w:.1f}" '
            f'height="{max(2, bot - top):.1f}" rx="{max(1, 2 * u):.1f}" fill="{col}"/>'
            f'<rect x="{x - body_w / 2:.1f}" y="{ch + gap + vol_h - vb:.1f}" '
            f'width="{body_w:.1f}" height="{vb:.1f}" fill="{col}" fill-opacity=".35"/></g>')
    build_at, build_for = 0.5, max(1.4, seconds * 0.6)
    js = [f'tl.fromTo(".cd",{{opacity:0,y:{int(10 * u)}}},{{opacity:1,y:0,duration:0.35,'
          f'ease:"power1.out",stagger:{build_for / n:.3f}}},{build_at});']
    if ind == "ema":
        k, ema, pts = 2 / (9 + 1), data[0][3], []
        for i, cand in enumerate(data):
            ema = cand[3] * k + ema * (1 - k)
            pts.append(f"{slot * i + slot / 2:.1f},{y(ema)}")
        length = vw * 1.6
        parts.append(f'<polyline id="ema" points="{" ".join(pts)}" fill="none" '
                     f'stroke="{ctx["amber"]}" stroke-width="{max(2, 3 * u):.1f}" '
                     f'stroke-dasharray="{length:.0f}" stroke-dashoffset="{length:.0f}"/>'
                     f'<text id="emal" x="{vw - slot * 2:.1f}" y="{y(ema) + 34 * u:.1f}" text-anchor="end" '
                     f'fill="{ctx["amber"]}" font-size="{int(24 * u)}" font-weight="700">'
                     f'EMA 9</text>')
        js.append(f'tl.to("#ema",{{strokeDashoffset:0,duration:{build_for:.2f},ease:"none"}},'
                  f'{build_at:.2f});tl.fromTo("#emal",{{opacity:0}},{{opacity:1,duration:0.4}},'
                  f'{build_at + build_for:.2f});')
    if rsi_h:
        top0 = ch + gap + vol_h + gap
        moves = [data[i][3] - data[i - 1][3] for i in range(1, n)]
        warm = moves[:5] or [0.0]
        avg_g = sum(max(m, 0) for m in warm) / len(warm)
        avg_l = sum(max(-m, 0) for m in warm) / len(warm)
        rsi_pts = []
        for i, mv in enumerate(moves, start=1):  # Wilder smoothing after a short warm-up
            avg_g = (avg_g * 5 + max(mv, 0)) / 6
            avg_l = (avg_l * 5 + max(-mv, 0)) / 6
            rsi = 100 - 100 / (1 + avg_g / avg_l) if avg_l else 70.0
            if i >= 4:
                rsi_pts.append(f"{slot * i + slot / 2:.1f},"
                               f"{top0 + (100 - rsi) / 100 * rsi_h:.1f}")
        for lvl in (70, 30):
            yy = top0 + (100 - lvl) / 100 * rsi_h
            parts.append(f'<line x1="0" y1="{yy:.1f}" x2="{vw}" y2="{yy:.1f}" '
                         f'stroke="{ctx["fg"]}" stroke-opacity=".25" stroke-dasharray="6 6"/>'
                         f'<text x="{vw}" y="{yy - 6 * u:.1f}" text-anchor="end" '
                         f'fill="{ctx["fg"]}" fill-opacity=".5" font-size="{int(20 * u)}">'
                         f'{lvl}</text>')
        parts.append(f'<text x="0" y="{top0 - 6 * u:.1f}" fill="{ctx["acc"]}" '
                     f'font-size="{int(22 * u)}" font-weight="700">RSI 14</text>'
                     f'<polyline id="rsi" points="{" ".join(rsi_pts)}" fill="none" '
                     f'stroke="{ctx["acc"]}" stroke-width="{max(2, 3 * u):.1f}" '
                     f'stroke-dasharray="{vw * 2:.0f}" stroke-dashoffset="{vw * 2:.0f}"/>')
        js.append(f'tl.to("#rsi",{{strokeDashoffset:0,duration:{build_for:.2f},ease:"none"}},'
                  f'{build_at:.2f});')
    if p.get("marker_label"):
        mi = int(n * 0.7)
        mx = slot * mi + slot / 2
        my = y(data[mi][2]) + 18 * u
        parts.append(f'<g id="mk"><path d="M{mx:.1f},{my:.1f} l{-12 * u:.1f},{22 * u:.1f} '
                     f'h{24 * u:.1f} z" fill="{ctx["amber"]}"/><text x="{mx:.1f}" '
                     f'y="{my + 52 * u:.1f}" text-anchor="middle" fill="{ctx["amber"]}" '
                     f'font-size="{int(26 * u)}" font-weight="800">{e(p.get("marker_label"))}'
                     f'</text></g>')
        js.append(f'tl.fromTo("#mk",{{opacity:0,y:{int(14 * u)}}},{{opacity:1,y:0,duration:0.6,'
                  f'ease:"back.out(2)"}},{build_at + build_for * 0.72:.2f});')
    parts.append("</svg>")
    note = f'<div class="vnote a">{e(p.get("note"))}</div>' if p.get("note") else ""
    body = (_headline(p, e) + f'<div class="viz">{"".join(parts)}'
            f'<div class="tag">illustrative chart, not real data</div>{note}</div>')
    return body, _stagger(".a", 0.15, 0.2) + _emph_js(seconds) + "".join(js)


def _flow_scene(p: dict, e, portrait: bool, seconds: float, ctx: dict) -> tuple[str, str]:
    """Strategy blocks wired in order, lighting up one after another (the builder's model)."""
    u = ctx["unit"]
    steps = [s for s in (p.get("steps") or []) if s][:6] or ["Market feed", "Indicator",
                                                           "Condition", "Risk rule", "Order"]
    bw = int((640 if portrait else 520) * u)
    bh = int(96 * u)
    gap = int(44 * u)
    blocks, js = [], []
    total = len(steps)
    light_for = max(1.2, seconds * 0.6)
    for i, label in enumerate(steps):
        arrow = ("" if i == total - 1 else
                 f'<div class="fa" style="height:{gap}px;display:flex;justify-content:center;'
                 f'align-items:center;color:{ctx["acc"]};font-size:{int(34 * u)}px">&darr;</div>')
        blocks.append(
            f'<div class="fb" style="width:{bw}px;height:{bh}px;margin:0 auto;border-radius:'
            f'{int(18 * u)}px;border:{max(2, int(3 * u))}px solid {ctx["acc"]}66;background:'
            f'{ctx["acc"]}14;display:flex;align-items:center;gap:{int(20 * u)}px;padding:0 '
            f'{int(26 * u)}px;box-sizing:border-box;font-size:{int(36 * u)}px;font-weight:750">'
            f'<span style="flex:none;width:{int(46 * u)}px;height:{int(46 * u)}px;border-radius:'
            f'50%;background:{ctx["acc"]};color:{ctx["bg"]};display:flex;align-items:center;'
            f'justify-content:center;font-size:{int(24 * u)}px">{i + 1}</span>{e(label)}</div>'
            + arrow)
        at = 0.6 + light_for * i / total
        js.append(f'tl.fromTo(".fw > .fb:nth-child({2 * i + 1})",'
                  f'{{opacity:0,x:-20}},{{opacity:1,x:0,duration:0.6,ease:"power2.out"}},{at:.2f});')
        js.append(f'tl.to(".fw > .fb:nth-child({2 * i + 1})",{{borderColor:"{ctx["acc"]}",'
                  f'backgroundColor:"{ctx["acc"]}33",duration:0.4}},{at + 0.3:.2f});')
    note = f'<div class="vnote a">{e(p.get("note"))}</div>' if p.get("note") else ""
    body = (_headline(p, e) + f'<div class="viz"><div class="fw">{"".join(blocks)}</div>'
            f'{note}</div>')
    js.append(f'tl.fromTo(".fa",{{opacity:0}},{{opacity:1,duration:0.4,'
              f'stagger:{light_for / total:.2f}}},0.9);')
    return body, _stagger(".a", 0.15, 0.2) + "".join(js)


def _tiles_scene(p: dict, e, portrait: bool, seconds: float, ctx: dict) -> tuple[str, str]:
    """Numbered tiles that fill in one by one, some flagged: a count you can watch grow."""
    try:
        count = max(1, min(30, int(str(p.get("count") or "").strip() or 0) or 7))
    except ValueError:
        count = 7
    hits = set()
    for raw in p.get("highlight") or []:
        try:
            hits.add(int(str(raw).strip()))
        except ValueError:
            pass
    u = ctx["unit"]
    cols = min(count, 7 if portrait else 10)
    avail = ctx["w"] - 2 * (60 if portrait else 200) * u
    gap = 16 * u
    side = int(min(130 * u, (avail - gap * (cols - 1)) / cols))
    tiles = "".join(f'<div class="tile{" hit" if i in hits else ""}" '
                    f'style="width:{side}px;height:{side}px;font-size:{int(side * 0.38)}px">'
                    f'{i}</div>' for i in range(1, count + 1))
    grid = (f'<div class="tiles" style="grid-template-columns:repeat({cols},{side}px)">'
            f'{tiles}</div>')
    label = (f'<div class="kicker a" style="text-align:center">{e(p.get("label"))}</div>'
             if p.get("label") else "")
    note = (f'<div class="vnote a">{e(p.get("note"))}</div>' if p.get("note") else "")
    fill_for = max(1.0, seconds * 0.55)
    js = (f'tl.fromTo(".tile",{{opacity:0,scale:.6}},{{opacity:1,scale:1,duration:0.28,'
          f'ease:"back.out(2)",stagger:{fill_for / count:.3f}}},0.45);')
    return (_headline(p, e) + f'<div class="viz">{label}{grid}{note}</div>',
            _stagger(".a", 0.15, 0.2) + _emph_js(seconds) + js)


def _endcard_scene(p: dict, e, portrait: bool, seconds: float, ctx: dict) -> tuple[str, str]:
    """The last card of every video: the ask, a QR code to the platform, the address, and the
    full risk disclosure. Props come from the render stage, not the model."""
    u = ctx["unit"]
    box = int((520 if portrait else 400) * u)
    pad = int(p.get("qr_pad") or 0) or int(box * 0.08)
    qr = (f'<div class="qrbox q" style="width:{box}px;padding:{pad}px;box-sizing:border-box">'
          f'{p.get("qr_svg") or ""}</div>')
    head = (f'<h1 class="a">{e(p.get("headline"))}</h1>'
            + (f'<h1 class="a go">&rarr; {e(p.get("subhead"))}</h1>' if p.get("subhead") else ""))
    site = f'<div class="site a">{e(p.get("site"))}</div>'
    disc = f'<div class="disc a">{e(p.get("disclaimer"))}</div>' if p.get("disclaimer") else ""
    if portrait:
        body = (f'<div class="top">{head}</div>'
                f'<div class="viz" style="top:{int(560 * u)}px">{qr}{site}</div>'
                f'<div class="viz" style="top:{int(1290 * u)}px">{disc}</div>')
    else:
        body = (f'<div style="position:absolute;left:{int(160 * u)}px;top:0;bottom:0;'
                f'width:{int(860 * u)}px;display:flex;flex-direction:column;'
                f'justify-content:center;gap:{int(30 * u)}px">{head}{disc}</div>'
                f'<div style="position:absolute;right:{int(200 * u)}px;top:{int(220 * u)}px">'
                f'{qr}{site}</div>')
    js = (_stagger(".a", 0.15, 0.22)
          + 'tl.fromTo(".q",{opacity:0,scale:.85},{opacity:1,scale:1,duration:0.6,'
            'ease:"back.out(1.6)"},0.35);')
    return body, js


def _promo_scene(p: dict, e, portrait: bool, seconds: float, ctx: dict) -> tuple[str, str]:
    """The advertisement: the brand, what it is, the capability that fits the story, the ask.

    Deliberately unlike the news scenes (a labelled card on an accent panel) so a viewer can
    tell the advertisement from the reporting. The words come from the approved brief."""
    u, acc, fg, bg = ctx["unit"], ctx["acc"], ctx["fg"], ctx["bg"]
    items = "".join(
        f'<div class="item a"><div class="dot">&#10003;</div><div>{e(t)}</div></div>'
        for t in (p.get("items") or [])[:3])
    width = int((900 if portrait else 1500) * u)
    body = (
        f'<div style="position:absolute;left:50%;top:{int((260 if portrait else 120) * u)}px;'
        f'transform:translateX(-50%);width:{width}px;box-sizing:border-box;'
        f'padding:{int(56 * u)}px;border-radius:{int(36 * u)}px;background:{fg}10;'
        f'border:{max(2, int(3 * u))}px solid {acc}aa">'
        f'<div class="a" style="display:inline-block;padding:{int(10 * u)}px {int(26 * u)}px;'
        f'border-radius:999px;background:{acc};color:{bg};font-weight:900;'
        f'font-size:{int(30 * u)}px;letter-spacing:.06em">VYOMQUANT</div>'
        f'<div class="a" style="font-size:{int(30 * u)}px;opacity:.8;margin:{int(16 * u)}px 0 0;'
        f'letter-spacing:.04em">Algorithmic crypto trading platform</div>'
        f'<h1 class="a" style="margin-top:{int(34 * u)}px;font-size:{int((76 if portrait else 72) * u)}px">'
        f'{e(p.get("headline"))}</h1>'
        f'<div class="sub a" style="margin-bottom:{int(30 * u)}px">{e(p.get("subhead"))}</div>'
        f'{items}'
        f'<div class="a" style="margin-top:{int(30 * u)}px;display:inline-block;'
        f'padding:{int(22 * u)}px {int(46 * u)}px;border-radius:999px;background:{acc};'
        f'color:{bg};font-weight:900;font-size:{int(42 * u)}px">{e(p.get("cta"))}</div></div>')
    return body, _stagger(".a", 0.2, 0.2)


def _template_body(template: str, p: dict, e, portrait: bool, page_label: str,
                   has_image: bool, seconds: float = 4.0,
                   ctx: dict | None = None) -> tuple[str, str]:
    ctx = ctx or {"w": 1080, "h": 1920 if portrait else 1080, "unit": 1.0, "bg": "#0a1628",
                  "acc": "#1e6fd9", "fg": "#ffffff", "red": "#ff7a6b", "amber": "#fbbf24"}
    if template == "line":
        return _line_scene(p, e, portrait, seconds, ctx)
    if template == "tiles":
        return _tiles_scene(p, e, portrait, seconds, ctx)
    if template == "candles":
        return _candles_scene(p, e, portrait, seconds, ctx)
    if template == "flow":
        return _flow_scene(p, e, portrait, seconds, ctx)
    if template == "endcard":
        return _endcard_scene(p, e, portrait, seconds, ctx)
    if template == "promo":
        return _promo_scene(p, e, portrait, seconds, ctx)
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
    emph = p.get("emphasis") or ""
    return (f'<div class="wrap">'
            f'<div class="bar a"></div><h1><span class="a" style="display:block">{e(headline)}'
            f'</span>' + (f'<span class="emph" style="display:block">{e(emph)}</span>'
                          if emph else "") + '</h1>'
            f'<div class="sub a">{e(sub)}</div></div>',
            _stagger(".a", 0.2, 0.25) + (_emph_js(seconds) if emph else ""))


def preview_json() -> str:
    """The template catalogue as the storyboard prompt shows it."""
    return json.dumps({name: {"use": t["use"], "props": {
        k: (f"list of up to {v[0]} short strings" if isinstance(v, list) else f"<= {v} chars")
        for k, v in t["fields"].items()}} for name, t in TEMPLATES.items()}, indent=1)
