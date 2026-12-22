"""Designed carousel slides: HTML templates rendered to PNG by HyperFrames on the media worker.

The Pillow renderer in `carousel.py` draws text on a flat colour. This draws each slide as a
designed card -- a cover with a hook, numbered points, a big-number slide, a checklist, a quote,
a bar chart, a side-by-side, and a closing call to action -- in the same five looks the videos
use (`looks.THEMES`), with the fonts HyperFrames bundles (Inter, Outfit, Montserrat, JetBrains
Mono), so text is crisp and on-brand.

ONE RENDER PER CAROUSEL. All slides go into one composition, one second each, rendered as a PNG
sequence at 1 fps: one Chrome launch for the whole carousel, one PNG per slide. Nothing animates,
so the root is `data-no-timeline` and the render does not wait for a timeline.

Every word on a slide goes through `compliance.check` before rendering (the caller does that via
`carousel.render`), and the last slide always carries the ASCI disclaimer.
"""
from __future__ import annotations

import html
import json
import logging
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import hyperframes, looks

log = logging.getLogger(__name__)

SIZE = (1080, 1350)
KINDS = ("cover", "point", "stat", "list", "quote", "chart", "compare", "source", "promo", "cta")


def available() -> tuple[bool, str]:
    return hyperframes.available()


def _hex(colour: str) -> str:
    raw = (colour or "").lower().replace("0x", "").lstrip("#")
    return "#" + raw if len(raw) == 6 else "#0a1628"


def normalise(slide: dict) -> dict:
    """Old-style {heading, text} slides become 'point' slides; unknown kinds too."""
    slide = dict(slide or {})
    kind = str(slide.get("kind") or "").lower()
    if kind not in KINDS:
        kind = "point"
    slide["kind"] = kind
    return slide


def _list(value, limit: int) -> list[str]:
    if isinstance(value, str):
        value = [v for v in value.split("\n") if v.strip()]
    return [" ".join(str(v).split())[:90] for v in (value or []) if str(v).strip()][:limit]


def _slide_body(s: dict, n: int, total: int, e, qr: dict | None = None) -> str:
    kind = s["kind"]
    heading = e(s.get("heading") or s.get("title") or "")
    text = e(s.get("text") or s.get("subtitle") or "")
    if kind == "cover":
        kicker = e(s.get("kicker") or "")
        return (f'<div class="center"><div class="kicker">{kicker}</div>'
                f'<h1 class="hook">{heading}</h1><div class="bar"></div>'
                f'<p class="lead">{text}</p></div>'
                f'<div class="swipe">Swipe <span>&rarr;</span></div>')
    if kind == "stat":
        return (f'<div class="center"><div class="kicker">{e(s.get("label") or heading)}</div>'
                f'<div class="big">{e(s.get("value") or "")}</div><div class="bar"></div>'
                f'<p class="lead">{e(s.get("note") or text)}</p></div>')
    if kind == "list":
        items = "".join(f'<li><span class="tick">&#10003;</span><span>{e(i)}</span></li>'
                        for i in _list(s.get("items"), 5))
        return (f'<div class="center"><h2>{heading}</h2><ul class="checks">{items}</ul>'
                f'<p class="lead small">{text}</p></div>')
    if kind == "quote":
        return (f'<div class="center"><div class="mark">&ldquo;</div>'
                f'<p class="quote">{e(s.get("quote") or s.get("text") or "")}</p>'
                f'<p class="attr">{e(s.get("attribution") or heading)}</p></div>')
    if kind == "chart":
        labels, values = _list(s.get("labels"), 6), s.get("values") or []
        nums = []
        for v in values[:len(labels)]:
            try:
                nums.append(float(str(v).replace(",", "").strip().rstrip("%")))
            except ValueError:
                nums.append(0.0)
        top = max([abs(x) for x in nums] or [1]) or 1
        unit = e(s.get("unit") or "")
        bars = "".join(
            f'<div class="crow"><div class="clab">{e(lab)}</div><div class="ctrack">'
            f'<div class="cbar" style="width:{max(3, abs(v) / top * 100):.1f}%"></div></div>'
            f'<div class="cval">{v:g}{unit}</div></div>' for lab, v in zip(labels, nums))
        return (f'<div class="center"><h2>{heading}</h2><div class="chart">{bars}</div>'
                f'<p class="lead small">{text}</p></div>')
    if kind == "compare":
        def col(title, items, cls):
            rows = "".join(f"<li>{e(i)}</li>" for i in _list(items, 4))
            return f'<div class="col {cls}"><h3>{e(title)}</h3><ul>{rows}</ul></div>'
        return (f'<div class="center"><h2>{heading}</h2><div class="cols">'
                f'{col(s.get("left_title"), s.get("left_items"), "l")}'
                f'{col(s.get("right_title"), s.get("right_items"), "r")}</div></div>')
    if kind == "source":
        # Attribution for a news carousel: who reported it, and the caveat. Never a link list
        # the reader cannot use on an image; the caption carries the URLs.
        items = "".join(f'<li><span class="tick">&#8599;</span><span>{e(i)}</span></li>'
                        for i in _list(s.get("items"), 4))
        return (f'<div class="center"><div class="kicker">Sources</div>'
                f'<h2>{heading or "Who reported it"}</h2><ul class="checks">{items}</ul>'
                f'<p class="lead small">{text}</p></div>')
    if kind == "promo":
        # The dedicated VyomQuant advertisement slide: the brand, what it is, the one capability
        # that fits the story. Wording comes from the brief, never from the model.
        items = "".join(f'<li><span class="tick">&#10003;</span><span>{e(i)}</span></li>'
                        for i in _list(s.get("items"), 3))
        return (f'<div class="center promo"><div class="adlabel">{e(s.get("kicker") or "")}'
                f'</div><h2>{heading}</h2><p class="lead">{text}</p>'
                f'<ul class="checks">{items}</ul></div>')
    if kind == "cta" and qr:
        # The closing slide sends people to the platform: the ask, a code to scan, and the
        # address as a button, so it works whether they scan, tap the link in bio or type it.
        return (f'<div class="center ctabox qrcta"><h1 class="hook">{heading}</h1>'
                f'<p class="lead">{text}</p>'
                f'<div class="qrbox" style="padding:{qr["pad"]}px">{qr["svg"]}</div>'
                f'<div class="scan">Scan to open</div>'
                f'<div class="button">Go to {e(qr["site"])} &rarr;</div></div>')
    if kind == "cta":
        return (f'<div class="center ctabox"><h1 class="hook">{heading}</h1>'
                f'<div class="bar mid"></div><p class="lead">{text}</p>'
                f'<div class="button">{e(s.get("button") or "Try it free")}</div></div>')
    # point
    return (f'<div class="center"><div class="num">{n:02d}</div><h2>{heading}</h2>'
            f'<p class="lead">{text}</p></div>')


QR_BOX = 330   # px on the 1080x1350 slide: large enough to scan from a phone held at arm's length


def compose(slides: list[dict], *, theme: str = looks.DEFAULT_THEME, handle: str = "",
            brand: str = "VyomQuant", disclaimer: str = "", qr_url: str = "") -> str:
    """One composition, one second per slide. With `qr_url`, the closing `cta` slide carries a
    QR code to it and a 'Go to <site>' button."""
    from . import qr as qrcode

    code = None
    if qr_url:
        svg, pad = qrcode.svg(qr_url, QR_BOX)
        code = {"svg": svg, "pad": pad, "site": qrcode.site_label()}
    t = looks.THEMES.get(theme, looks.THEMES[looks.DEFAULT_THEME])
    bg, acc, fg = _hex(t["primary"]), _hex(t["accent"]), _hex(t["text"])
    font = t["font"]
    light = theme == "clean"
    e = lambda v: html.escape(str(v or ""))  # noqa: E731
    slides = [normalise(s) for s in slides]
    total = len(slides)
    w, h = SIZE
    parts = []
    for i, s in enumerate(slides):
        dots = "".join(f'<i class="{"on" if j == i else ""}"></i>' for j in range(total))
        foot = (f'<div class="disc">{e(disclaimer)}</div>' if disclaimer and i == total - 1
                else "")
        parts.append(
            f'<div id="s{i}" class="clip slide" data-start="{i}" data-duration="1" '
            f'data-track-index="0"><div class="bg"></div><div class="orb"></div>'
            f'<div class="orb b"></div><div class="grid"></div>'
            f'<div class="top"><span class="brand">{e(brand)}</span>'
            f'<span class="count">{i + 1}/{total}</span></div>'
            f'{_slide_body(s, i if s["kind"] == "point" else i + 1, total, e,
                           code if i == total - 1 else None)}'
            f'<div class="bottom"><span class="handle">{e(handle)}</span>'
            f'<span class="dots">{dots}</span></div>{foot}</div>')
    card = "#ffffff" if light else "#ffffff0d"
    css = f"""
html,body{{margin:0;background:{bg}}}
#root{{position:absolute;inset:0;overflow:hidden}}
.slide{{position:absolute;inset:0;overflow:hidden;font-family:"{e(font)}",Inter,sans-serif;
 color:{fg}}}
.bg{{position:absolute;inset:0;background:linear-gradient(160deg,{bg} 0%,{bg} 55%,{acc}22 100%)}}
.orb{{position:absolute;width:760px;height:760px;right:-260px;top:-260px;border-radius:50%;
 background:radial-gradient(circle,{acc}55,transparent 65%)}}
.orb.b{{left:-320px;right:auto;top:auto;bottom:-360px;width:820px;height:820px;
 background:radial-gradient(circle,{acc}26,transparent 65%)}}
.grid{{position:absolute;inset:0;opacity:{0.06 if light else 0.08};background-image:
 linear-gradient({fg} 1px,transparent 1px),linear-gradient(90deg,{fg} 1px,transparent 1px);
 background-size:54px 54px}}
.top{{position:absolute;left:84px;right:84px;top:70px;display:flex;justify-content:space-between;
 font-size:30px;font-weight:700;letter-spacing:.02em}}
.count{{opacity:.6;font-weight:600}}
.center{{position:absolute;left:84px;right:84px;top:190px;bottom:230px;display:flex;
 flex-direction:column;justify-content:center}}
.kicker{{color:{acc};font-size:30px;font-weight:800;letter-spacing:.16em;text-transform:uppercase;
 margin-bottom:26px}}
.hook{{font-size:92px;line-height:1.04;margin:0;font-weight:900;letter-spacing:-.01em}}
h2{{font-size:70px;line-height:1.08;margin:0 0 34px;font-weight:850}}
.bar{{width:150px;height:12px;border-radius:8px;background:{acc};margin:38px 0}}
.bar.mid{{margin:38px auto}}
.lead{{font-size:44px;line-height:1.38;margin:0;opacity:.88}}
.lead.small{{font-size:36px;margin-top:30px;opacity:.75}}
.num{{font-size:150px;font-weight:900;line-height:1;color:{acc};opacity:.95;margin-bottom:24px}}
.big{{font-size:250px;font-weight:900;line-height:.95;text-shadow:0 0 60px {acc}66}}
.checks{{list-style:none;padding:0;margin:0}}
.checks li{{display:flex;gap:28px;align-items:center;font-size:46px;line-height:1.25;
 margin:0 0 30px;padding:26px 30px;border-radius:24px;background:{card};
 box-shadow:{"0 8px 30px #0f172a14" if light else "none"};border:1px solid {fg}1a}}
.tick{{flex:none;width:64px;height:64px;border-radius:50%;background:{acc};color:{bg};
 display:flex;align-items:center;justify-content:center;font-size:38px;font-weight:900}}
.mark{{font-size:260px;line-height:.6;color:{acc};font-weight:900}}
.quote{{font-size:64px;line-height:1.22;font-weight:800;margin:20px 0 30px}}
.attr{{font-size:36px;opacity:.7;margin:0}}
.chart{{display:flex;flex-direction:column;gap:28px}}
.crow{{display:flex;align-items:center;gap:22px;font-size:36px}}
.clab{{flex:0 0 260px;opacity:.9}}
.ctrack{{flex:1;height:58px;border-radius:14px;background:{fg}14;overflow:hidden}}
.cbar{{height:100%;border-radius:14px;background:linear-gradient(90deg,{acc},{acc}aa)}}
.cval{{flex:0 0 170px;text-align:right;font-weight:850}}
.cols{{display:flex;flex-direction:column;gap:30px}}
.col{{border-radius:28px;padding:36px 40px;background:{card};border:1px solid {fg}1f}}
.col.r{{border-color:{acc}aa}}
.col h3{{margin:0 0 18px;font-size:46px;color:{acc}}}
.col ul{{margin:0;padding-left:34px;font-size:38px;line-height:1.45}}
.ctabox{{text-align:center;align-items:center}}
.qrcta{{top:150px;bottom:200px}}
.qrcta .hook{{font-size:74px}}
.qrcta .lead{{font-size:38px;margin-top:22px}}
.qrbox{{width:{QR_BOX}px;box-sizing:border-box;background:#fff;border-radius:28px;
 margin-top:34px;box-shadow:0 18px 50px #0007}}
.qrbox svg{{display:block;width:100%;height:auto}}
.scan{{margin-top:16px;font-size:28px;font-weight:700;opacity:.75;letter-spacing:.04em}}
.qrcta .button{{margin-top:22px;padding:24px 56px;font-size:42px}}
.button{{margin-top:56px;padding:30px 70px;border-radius:999px;background:{acc};color:{bg};
 font-size:44px;font-weight:850}}
.swipe{{position:absolute;right:84px;bottom:150px;font-size:34px;font-weight:700;opacity:.8}}
.swipe span{{color:{acc}}}
.bottom{{position:absolute;left:84px;right:84px;bottom:74px;display:flex;
 justify-content:space-between;align-items:center;font-size:30px}}
.handle{{color:{acc};font-weight:700}}
.dots i{{display:inline-block;width:14px;height:14px;border-radius:50%;margin-left:10px;
 background:{fg}40}}
.dots i.on{{background:{acc};width:40px;border-radius:8px}}
.promo{{justify-content:flex-start;top:170px;bottom:200px}}
.promo h2{{margin-top:6px;font-size:60px;margin-bottom:22px}}
.promo .lead{{font-size:36px;line-height:1.32;margin-bottom:26px}}
.promo .checks li{{font-size:36px;padding:16px 24px;margin-bottom:16px}}
.promo .tick{{width:52px;height:52px;font-size:30px}}
.adlabel{{align-self:flex-start;padding:12px 28px;border-radius:999px;background:{acc};
 color:{bg};font-size:30px;font-weight:900;letter-spacing:.04em;margin-bottom:22px}}
.disc{{position:absolute;left:84px;right:84px;bottom:120px;font-size:24px;line-height:1.35;
 opacity:.65}}
"""
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>{css}</style></head>
<body><div id="root" data-composition-id="main" data-start="0" data-duration="{total}"
 data-width="{w}" data-height="{h}" data-no-timeline>
{''.join(parts)}
</div></body></html>"""


def render(slides: list[dict], out_dir: Path, *, theme: str, handle: str, brand: str,
           disclaimer: str, qr_url: str = "") -> list[Path]:
    """Render every slide to `out_dir/slide-N.png` in one HyperFrames pass."""
    binary = hyperframes._bin()
    if not binary:
        raise RuntimeError(hyperframes.available()[1])
    markup = compose(slides, theme=theme, handle=handle, brand=brand, disclaimer=disclaimer,
                     qr_url=qr_url)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="hfc-") as tmp:
        project = Path(tmp)
        (project / "index.html").write_text(markup, encoding="utf-8")
        frames = project / "frames"
        cmd = [binary, "render", str(project), "-o", str(frames), "--format", "png-sequence",
               "-f", "1", "-w", "1", "--quiet"]
        result = subprocess.run(cmd, cwd=project, env=hyperframes._env(), capture_output=True,
                                text=True, timeout=hyperframes.RENDER_TIMEOUT)
        pngs = sorted(frames.rglob("*.png")) if frames.exists() else []
        if result.returncode != 0 or len(pngs) < len(slides):
            tail = (result.stderr or result.stdout or "")[-800:]
            raise RuntimeError(f"carousel render failed ({result.returncode}, "
                               f"{len(pngs)} frames): {tail}")
        paths = []
        for i, png in enumerate(pngs[:len(slides)]):
            dest = out_dir / f"slide-{i + 1}.png"
            _flatten(png, dest)
            paths.append(dest)
    return paths


def _flatten(source: Path, dest: Path) -> None:
    """PNG sequences are RGBA; social platforms want an opaque image."""
    try:
        from PIL import Image

        with Image.open(source) as img:
            img.convert("RGB").save(dest, "PNG", optimize=True)
    except ImportError:
        shutil.copyfile(source, dest)


def prompt_spec() -> str:
    """The slide vocabulary as the copywriting prompt shows it."""
    return json.dumps({
        "cover": {"kicker": "2-4 words", "heading": "the hook, max 9 words",
                  "text": "one line promise, max 14 words"},
        "point": {"heading": "max 7 words", "text": "max 30 words"},
        "stat": {"value": "a factual figure (fee, count, time) - never a return or win rate",
                 "label": "what it is", "note": "max 20 words"},
        "list": {"heading": "max 7 words", "items": "3-5 items, max 8 words each"},
        "quote": {"quote": "max 22 words, a principle not a testimonial", "attribution": "short"},
        "chart": {"heading": "max 7 words", "labels": "2-5 labels",
                  "values": "plain numbers matching labels", "unit": "%, s, ₹ ..."},
        "compare": {"heading": "max 7 words", "left_title": "x", "left_items": "2-4",
                    "right_title": "y", "right_items": "2-4"},
        "source": {"heading": "max 5 words", "items": "the publishers that reported it",
                   "text": "max 18 words: what is confirmed and what is not"},
        "cta": {"heading": "max 7 words: a direct ask to go to the platform now",
                "text": "max 16 words: the one thing they can do there today"},
    }, indent=1)
