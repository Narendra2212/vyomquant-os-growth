"""QR codes to the platform, for the last frame of every video and the last slide of every
carousel. Vector (segno) for the designed renders, a bitmap for the Pillow fallbacks.

Every code carries UTM tags, so a visit that came from a scan is counted per piece of content
in the product's analytics.
"""
from __future__ import annotations

import io
import os
import re


def available() -> bool:
    """segno is a worker dependency. Without it a slide or video is still made, without the
    code, rather than failing the whole render."""
    try:
        import segno  # noqa: F401
    except ImportError:
        return False
    return True


def site() -> str:
    """The platform's address, e.g. https://vyomquant.in."""
    return os.getenv("VIDEO_PRODUCT_SITE", os.getenv("APP_URL", "https://vyomquant.in"))


def site_label() -> str:
    """What is printed under the code: the bare domain people can type."""
    raw = os.getenv("VIDEO_QR_LABEL", "").strip() or site()
    return re.sub(r"^https?://(www\.)?", "", raw).rstrip("/")


def tracked_url(source: str, campaign: str) -> str:
    """The address the code opens. VIDEO_QR_URL overrides the base (Setup → Video)."""
    base = os.getenv("VIDEO_QR_URL", "").strip() or site().rstrip("/") + "/"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}utm_source={source}&utm_medium=qr&utm_campaign={campaign}"


def svg(url: str, box_px: int) -> tuple[str, int]:
    """(inline SVG, padding px) for a code drawn `box_px` wide on a white tile. The padding is
    the four-module quiet zone the QR spec asks for, which scanners need on a busy picture."""
    import segno

    code = segno.make(url, error="m")
    modules = code.symbol_size(border=0)[0]
    out = code.svg_inline(scale=10, border=0, omitsize=True, dark="#0b111b")
    return out, int(box_px * 4 / (modules + 8))


def image(url: str, side: int):
    """A Pillow image of the code, `side` pixels square, quiet zone included."""
    import segno
    from PIL import Image

    buf = io.BytesIO()
    segno.make(url, error="m").save(buf, kind="png", scale=20, border=4)
    return Image.open(io.BytesIO(buf.getvalue())).convert("RGB").resize((side, side),
                                                                        Image.NEAREST)
