"""Checks on the media a renderer actually produced, not on what it was asked to draw.

A renderer returning 0 and a file existing proves very little: a slide can be blank, a brand mark
can fall outside the frame, a QR code can be unreadable, a scene can be missing from the final
cut. These helpers open the real output and look:

* `verify_slide`      decode a carousel PNG, check its size, that it is not blank, that the brand
                      regions the templates reserve actually hold drawn marks, and (closing slide)
                      that the QR code decodes to the approved address;
* `decode_qr`         read a QR code from an image (OpenCV's detector);
* `frame_at`          one frame of a video at a time, via FFmpeg;
* `similarity`        how alike two frames are (grey, downscaled, optionally a region), so a test
                      or the render stage can prove a scene's picture is in the final cut;
* `transcribe`        what is said in a window of a video (faster-whisper, when installed).

Brand-mark presence is checked by contrast inside the region each template reserves for the mark,
not by OCR: no OCR engine ships in the worker image. Combined with the template fixing where the
mark is drawn, that catches the real failures (mark missing, clipped, drawn off-canvas, blank
slide) without a heavyweight dependency. Text the QR code carries is checked exactly.
"""
from __future__ import annotations

import hashlib
import logging
import os
import subprocess
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: Regions (left, top, right, bottom) on the 1080x1350 slide where each renderer draws the brand.
#: `html` is carouselhtml (brand name top-left, handle bottom-left); `basic` is the Pillow
#: fallback (accent bar top-left, handle bottom-left).
BRAND_REGIONS: dict[str, dict[str, tuple[int, int, int, int]]] = {
    "html": {"brand": (80, 58, 560, 118), "handle": (80, 1232, 620, 1292)},
    "basic": {"brand": (90, 90, 230, 112), "handle": (90, 1244, 620, 1300)},
}

#: Minimum share of a region's pixels that must differ from its background for a mark to count
#: as drawn. Text at 30px covers roughly 8-20% of its box; an empty gradient covers ~0%.
MIN_INK = float(os.getenv("MEDIA_VERIFY_MIN_INK", "0.02"))
#: ...and at most this: far more means slide content has run into the mark and covers it.
MAX_INK = float(os.getenv("MEDIA_VERIFY_MAX_INK", "0.16"))


def ink(image, box: tuple[int, int, int, int], *, threshold: int = 60) -> float:
    """Share of pixels in `box` that stand out from the region's median colour."""
    from PIL import ImageStat

    region = image.convert("L").crop(box)
    median = ImageStat.Stat(region).median[0]
    pixels = list(region.getdata())
    if not pixels:
        return 0.0
    return sum(1 for p in pixels if abs(p - median) > threshold) / len(pixels)


def decode_qr(source) -> str | None:
    """The text of the first QR code in an image path or PIL image; None when none is read.

    Raises `RuntimeError` when no decoder is installed, so a caller cannot mistake "could not
    check" for "checked and absent".
    """
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError as exc:  # pragma: no cover - depends on the image
        raise RuntimeError("No QR decoder is installed here (opencv-python-headless).") from exc
    from PIL import Image

    image = source if hasattr(source, "convert") else Image.open(source)
    rgb = np.array(image.convert("RGB"))
    detector = cv2.QRCodeDetector()
    for scale in (1.0, 0.5, 2.0):
        arr = rgb if scale == 1.0 else cv2.resize(rgb, None, fx=scale, fy=scale)
        text, _, _ = detector.detectAndDecode(arr)
        if text:
            return text
    return None


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def same_destination(found: str | None, expected: str) -> bool:
    """A decoded QR matches the address it was asked to encode (tracking query included)."""
    return bool(found) and found.strip() == (expected or "").strip()


def verify_slide(path: Path, index: int, *, renderer: str, size: tuple[int, int],
                 qr_url: str = "") -> dict[str, Any]:
    """Open one rendered slide and check it. Never raises; the result says what failed."""
    from PIL import Image, ImageStat

    out: dict[str, Any] = {"index": index, "ok": False, "renderer": renderer}
    try:
        with Image.open(path) as probe:
            probe.verify()                       # a truncated or corrupt PNG fails here
        image = Image.open(path)
        image.load()
    except Exception as exc:  # noqa: BLE001 - any decode failure is the finding
        out["detail"] = f"the image does not decode ({type(exc).__name__})"
        return out
    out.update(width=image.width, height=image.height, bytes=path.stat().st_size,
               sha256=sha256(path))
    problems: list[str] = []
    if (image.width, image.height) != tuple(size):
        problems.append(f"size {image.width}x{image.height}, expected {size[0]}x{size[1]}")
    if ImageStat.Stat(image.convert("L")).stddev[0] < 4:
        problems.append("the slide is blank")
    regions = BRAND_REGIONS.get(renderer) or BRAND_REGIONS["html"]
    marks = {name: round(ink(image, box), 4) for name, box in regions.items()}
    out["brand_ink"] = marks
    for name, value in marks.items():
        if value < MIN_INK:
            problems.append(f"no {name} mark drawn in its reserved area")
        elif value > MAX_INK:
            problems.append(f"slide content overlaps the {name} mark")
    if qr_url:
        try:
            decoded = decode_qr(image)
        except RuntimeError as exc:
            decoded, problems = None, problems + [str(exc)]
        out["qr"] = decoded or ""
        if decoded is not None and not same_destination(decoded, qr_url):
            problems.append(f"the QR code reads {decoded!r}, not the approved address")
        elif decoded is None and not any("decoder" in p for p in problems):
            problems.append("the closing slide's QR code cannot be read")
    out["ok"] = not problems
    if problems:
        out["detail"] = "; ".join(problems)
    return out


# ---------------------------------------------------------------------------------------------
# Video
# ---------------------------------------------------------------------------------------------

def _ffmpeg() -> str:
    return os.getenv("FFMPEG_BIN", "ffmpeg")


def frame_at(video: Path, seconds: float, destination: Path) -> Path:
    """One frame of `video` at `seconds`, as a PNG."""
    subprocess.run([_ffmpeg(), "-y", "-loglevel", "error", "-ss", f"{max(0.0, seconds):.3f}",
                    "-i", str(video), "-frames:v", "1", str(destination)],
                   check=True, capture_output=True, timeout=120)
    return destination


def similarity(a: Path, b: Path, *, box_fraction: tuple[float, float, float, float] | None
               = None) -> float:
    """1.0 for identical frames, ~0 for unrelated ones. Grey, 96px wide, mean absolute diff.

    `box_fraction` (left, top, right, bottom as fractions) restricts the comparison to a region,
    so burned-in captions or a logo over part of the frame do not count against a match.
    """
    from PIL import Image, ImageChops, ImageStat

    def load(p: Path):
        img = Image.open(p).convert("L")
        if box_fraction:
            w, h = img.size
            l, t, r, btm = box_fraction
            img = img.crop((int(l * w), int(t * h), int(r * w), int(btm * h)))
        return img.resize((96, max(1, int(96 * img.height / max(1, img.width)))))

    x, y = load(a), load(b)
    if x.size != y.size:
        y = y.resize(x.size)
    diff = ImageStat.Stat(ImageChops.difference(x, y)).mean[0]
    return max(0.0, 1.0 - diff / 255.0 * 4)


def transcribe(video: Path, start: float, end: float, workdir: Path) -> str | None:
    """Words spoken between `start` and `end`; None when no recogniser is installed."""
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ImportError:
        return None
    # Decoded here with FFmpeg to 16 kHz mono float samples, and handed to the model as an
    # array: faster-whisper's own file decoder needs a newer PyAV than the worker image has
    # (seen in production: "open() got an unexpected keyword argument 'metadata_errors'").
    # `-t` (a length), not `-to`: after an input seek `-to` is read as a length too, which made
    # the window run far past the advertisement.
    import numpy as np  # type: ignore

    raw = subprocess.run([_ffmpeg(), "-loglevel", "error", "-ss", f"{max(0.0, start):.3f}",
                          "-t", f"{max(0.1, end - start):.3f}", "-i", str(video), "-ac", "1",
                          "-ar", "16000", "-f", "f32le", "-"],
                         check=True, capture_output=True, timeout=120).stdout
    samples = np.frombuffer(raw, dtype=np.float32)
    if samples.size == 0:
        return ""
    model = WhisperModel(os.getenv("MEDIA_VERIFY_ASR_MODEL", "base.en"), device="cpu",
                         compute_type="int8")
    segments, _ = model.transcribe(samples, language="en", beam_size=1)
    return " ".join(s.text.strip() for s in segments)


def spoken_brand(transcript: str, brand: str) -> bool:
    """Speech recognisers split or respell a coined name ("Vyom Quant", "Viom quant")."""
    import re

    norm = re.sub(r"[^a-z]", "", (transcript or "").lower())
    target = re.sub(r"[^a-z]", "", brand.lower())
    if target in norm:
        return True
    # Accept the common recogniser spellings of the first syllable, with "quant" intact.
    return bool(re.search(r"(vyom|viom|vio|veom|vayom|biom|vium|bion|vion)\s?(e)?quant", norm))
