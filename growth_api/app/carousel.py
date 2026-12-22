"""Carousel slides: generated copy rendered to branded images, stored as media assets.

An Instagram carousel (and a LinkedIn/Telegram/Discord album, and a Bluesky or Mastodon image) is
the one common format that is neither text nor video: it is several *images of text*. The model
writes the slides; this module draws them. Nothing here publishes -- the images become
`media_assets` rows through `storage.save_path`, exactly like a video render, and the caller
attaches them to a publishing item in order.

WHY PILLOW, AND WHY IT RUNS ON THE WORKER. Pillow is in the worker image beside FFmpeg and the
DejaVu fonts; the API image's requirements are deliberately frozen. So `carousel_render` is a
heavy job kind and runs where the fonts are. `available()` reports a missing Pillow or font in a
sentence rather than raising at import time, so importing this module is always safe.

DESIGN RULES THAT KEEP SLIDES PUBLISHABLE.

* 1080x1350 (4:5), the tallest ratio Instagram's feed accepts without cropping, which also reads
  well in LinkedIn and Telegram albums.
* Text is wrapped to the measured pixel width, and the font shrinks until the block fits, so a
  long slide is never silently clipped at the bottom edge.
* The final slide carries the short ASCI disclaimer. Compliance applies to what people see, and
  a carousel's caption is not what people see first.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
from pathlib import Path

log = logging.getLogger(__name__)

SIZE = (1080, 1350)
MARGIN = 96
MAX_SLIDES = 10


def _colour(name: str, default: str) -> str:
    value = (os.getenv(name) or "").strip()
    return value if value.startswith("#") and len(value) in (4, 7) else default


def palette() -> dict:
    return {"bg": _colour("CAROUSEL_BG", "#0B1020"), "fg": _colour("CAROUSEL_FG", "#F5F7FF"),
            "accent": _colour("CAROUSEL_ACCENT", "#4F8CFF"),
            "muted": _colour("CAROUSEL_MUTED", "#9AA4C0")}


def _font_path(bold: bool = False) -> str:
    from . import video
    configured = os.getenv("CAROUSEL_FONT_BOLD" if bold else "CAROUSEL_FONT", "").strip()
    if configured and Path(configured).is_file():
        return configured
    if bold:
        for candidate in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                          "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"):
            if Path(candidate).is_file():
                return candidate
    return video.find_font()


def available() -> tuple[bool, str]:
    try:
        import PIL  # noqa: F401
    except ImportError:
        return False, ("Pillow is not installed here. Carousel rendering runs on the worker, "
                       "whose image installs it; start the worker or install Pillow.")
    if not _font_path():
        return False, "No TrueType font was found. Set CAROUSEL_FONT to a .ttf path."
    return True, "Pillow and a font are available."


def _wrap(draw, text: str, font, width: int) -> list[str]:
    lines: list[str] = []
    for paragraph in (text or "").split("\n"):
        words, line = paragraph.split(), ""
        for word in words:
            trial = f"{line} {word}".strip()
            if draw.textlength(trial, font=font) <= width:
                line = trial
            else:
                if line:
                    lines.append(line)
                line = word
        lines.append(line)
    return lines


def _fit(draw, text: str, path: str, start: int, minimum: int, width: int, height: int):
    """The largest font size at which `text` wraps into the box. Returns (font, lines, size)."""
    from PIL import ImageFont
    size = start
    while True:
        font = ImageFont.truetype(path, size)
        lines = _wrap(draw, text, font, width)
        if len(lines) * int(size * 1.3) <= height or size <= minimum:
            return font, lines, size
        size -= 4


def render_slide(slide: dict, index: int, total: int, destination: Path, *,
                 handle: str = "", disclaimer: str = "", qr_url: str = "") -> Path:
    """Draw one slide to a PNG. `slide` has `heading` and `text`; with `qr_url` the slide also
    carries a QR code to it and the site address (the closing slide)."""
    from PIL import Image, ImageDraw, ImageFont

    colours = palette()
    image = Image.new("RGB", SIZE, colours["bg"])
    draw = ImageDraw.Draw(image)
    width = SIZE[0] - 2 * MARGIN
    bold, regular = _font_path(bold=True) or _font_path(), _font_path()

    draw.rectangle([MARGIN, MARGIN, MARGIN + 120, MARGIN + 10], fill=colours["accent"])
    y = MARGIN + 60
    heading = str(slide.get("heading") or "").strip()
    if heading:
        font, lines, size = _fit(draw, heading, bold, 84, 48, width, 420)
        for line in lines:
            draw.text((MARGIN, y), line, font=font, fill=colours["fg"])
            y += int(size * 1.25)
        y += 40
    body = str(slide.get("text") or "").strip()
    footer_top = SIZE[1] - MARGIN - (150 if disclaimer else 60)
    if qr_url:
        from . import qr

        side = 330
        top = footer_top - side - 90
        image.paste(qr.image(qr_url, side), ((SIZE[0] - side) // 2, top))
        label = f"Go to {qr.site_label()}"
        font = ImageFont.truetype(bold, 44)
        draw.text(((SIZE[0] - draw.textlength(label, font=font)) / 2, top + side + 24), label,
                  font=font, fill=colours["accent"])
        footer_top_text = top - 30          # the body text stops above the code
    else:
        footer_top_text = footer_top
    if body:
        font, lines, size = _fit(draw, body, regular, 56, 30, width, footer_top_text - y - 20)
        for line in lines:
            draw.text((MARGIN, y), line, font=font, fill=colours["fg"])
            y += int(size * 1.3)

    small = ImageFont.truetype(regular, 30)
    if disclaimer:
        for i, line in enumerate(_wrap(draw, disclaimer, small, width)[:3]):
            draw.text((MARGIN, footer_top + i * 38), line, font=small, fill=colours["muted"])
    draw.text((MARGIN, SIZE[1] - MARGIN), handle, font=small, fill=colours["accent"])
    counter = f"{index + 1}/{total}"
    draw.text((SIZE[0] - MARGIN - draw.textlength(counter, font=small), SIZE[1] - MARGIN),
              counter, font=small, fill=colours["muted"])
    image.save(destination, "PNG", optimize=True)
    return destination


def _slide_text(slide: dict) -> str:
    parts = []
    for value in slide.values():
        parts.extend(value if isinstance(value, list) else [value])
    return " ".join(str(p) for p in parts if p and isinstance(p, (str, int, float)))


#: The closing slide when the copy did not end on one. Every carousel ends by sending people
#: to the platform, with a QR code to it.
DEFAULT_CTA = {"kind": "cta", "heading": "Try it yourself on VyomQuant",
               "text": "Backtest and paper trade your own rules before risking real money."}


def with_closing_cta(slides: list[dict]) -> list[dict]:
    """The slides, ending on exactly one `cta` slide, within MAX_SLIDES."""
    slides = [s for s in slides if isinstance(s, dict)]
    closing = slides[-1] if slides and str(slides[-1].get("kind") or "") == "cta" \
        else dict(DEFAULT_CTA)
    body = [s for s in slides[:-1] if str(s.get("kind") or "") != "cta"] \
        if closing is slides[-1] else [s for s in slides if str(s.get("kind") or "") != "cta"]
    return body[:MAX_SLIDES - 1] + [closing]


def qr_campaign(slug: str) -> str:
    return "c-" + (re.sub(r"[^a-z0-9-]+", "-", (slug or "").lower()).strip("-")[:40] or "x")


def render(slides: list[dict], *, org_id: int, slug: str, handle: str = "",
           theme: str = "") -> list[dict]:
    """Render every slide and store each as a `media_assets` image. Returns the rows in order.

    Designed HTML slides (carouselhtml, HyperFrames on the worker) first; the Pillow renderer
    below is the fallback when HyperFrames is not available."""
    import json

    from . import carouselhtml, compliance, looks, storage
    from .db import one

    slides = [s for s in slides if isinstance(s, dict) and _slide_text(s).strip()]
    if len(slides) < 2:
        raise ValueError("A carousel needs at least two slides.")
    if os.getenv("CAROUSEL_QR", "true").strip().lower() not in ("0", "false", "no", "off"):
        from . import qr

        slides = with_closing_cta(slides)
        qr_url = qr.tracked_url("carousel", qr_campaign(slug)) if qr.available() else ""
        if not qr_url:
            log.warning("segno is not installed here: the closing slide has no QR code")
    else:
        slides, qr_url = slides[:MAX_SLIDES], ""
    blocked = compliance.check("\n".join(_slide_text(s) for s in slides), "internal",
                               kind="internal")
    if not blocked.ok:
        rules = ", ".join(sorted({b["rule"] for b in blocked.blocking}))
        raise ValueError(f"The slide copy failed the compliance check ({rules}).")
    handle = handle or os.getenv("CAROUSEL_HANDLE", "@vyomquant")
    theme = theme if theme in looks.THEMES else os.getenv("CAROUSEL_THEME", "midnight")
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        paths: list[Path] = []
        how = "html"
        if carouselhtml.available()[0]:
            try:
                paths = carouselhtml.render(slides, Path(tmp) / "html", theme=theme,
                                            handle=handle,
                                            brand=os.getenv("VIDEO_BRAND_NAME", "VyomQuant"),
                                            disclaimer=compliance.ASCI_FULL, qr_url=qr_url)
            except Exception:  # noqa: BLE001 - the Pillow renderer below still works
                log.exception("designed carousel render failed; using the basic renderer")
                paths = []
        if not paths:
            how = "basic"
            ok, why = available()
            if not ok:
                raise RuntimeError(why)
            for index, slide in enumerate(slides):
                last = index == len(slides) - 1
                items = "\n".join(slide.get("items") or [])
                plain = {"heading": slide.get("heading") or slide.get("title")
                         or slide.get("value") or "",
                         "text": "\n".join(p for p in (slide.get("text") or slide.get("note")
                                                       or slide.get("quote") or "",
                                                       items if slide.get("kind") in
                                                       ("promo", "source") else "") if p)
                         or items}
                paths.append(render_slide(plain, index, len(slides),
                                          Path(tmp) / f"slide-{index + 1}.png", handle=handle,
                                          disclaimer=compliance.ASCI_SHORT if last else "",
                                          qr_url=qr_url if last else ""))
        from . import media_verify
        checks = [media_verify.verify_slide(path, index + 1, renderer=how, size=SIZE,
                                            qr_url=qr_url if index == len(paths) - 1 else "")
                  for index, path in enumerate(paths)]
        for index, path in enumerate(paths):
            stored = storage.save_path(path, org_id=org_id, kind="image",
                                       filename=f"{slug}-slide-{index + 1}.png")
            rows.append(one(
                """INSERT INTO media_assets (org_id, kind, origin, provider, filename, mime,
                                             bytes, sha256, storage_key, width, height, probe)
                   VALUES (%s,'image','generated','render',%s,%s,%s,%s,%s,%s,%s,%s)
                   RETURNING *""",
                (org_id, stored.filename, stored.mime, stored.bytes, stored.sha256, stored.key,
                 SIZE[0], SIZE[1], json.dumps({"carousel_slide": index + 1, "renderer": how,
                                               "theme": theme,
                                               "verification": checks[index]}))))
            # What the image check found, for the caller's brand validation and manifest. The
            # rows are returned whatever it found: refusing is the caller's decision.
            rows[-1]["verification"] = checks[index]
            rows[-1]["slide"] = slides[index] if index < len(slides) else {}
    return rows
