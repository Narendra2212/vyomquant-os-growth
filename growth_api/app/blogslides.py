"""The slides of an article: its main points as short text cards above the body.

They travel as text and the website draws them, so they can be read by a search engine and a screen
reader, and they reflow on a phone. A slide has a title and at least one of:

    text      one or two sentences
    value     one large figure, such as "0.2%"
    items     a list of two to five short lines
    columns   two short lists side by side, each with a title

`problems` mirrors `slideProblems` in the website's `src/lib/blog/schema.js`, which decides.

A reviewer edits them as plain text (`to_text` / `from_text`):

    # Every trade has a price
    = 0.2%
    Paid on the way in and again on the way out.
    - The fee tier
    - The spread

    # Two tests
    [Without costs]
    - Looks good
    [With costs]
    - Shows the truth
"""
from __future__ import annotations

import re

from .blognews import UNSAFE, units

LOW, HIGH = 3, 8

SPEC = """Each slide is an object with `title` (3 to 80 characters, different on every slide) and one or two of:
- `text`: one or two sentences, up to 240 characters
- `value`: one figure or very short phrase shown large, up to 24 characters
- `items`: a list of 2 to 5 lines, up to 90 characters each
- `columns`: exactly two objects, each with `title` (up to 40 characters) and `items` (1 to 4 lines, up to 90 characters each)"""


def _line(value, low: int, high: int) -> bool:
    return (isinstance(value, str) and value.strip() == value and low <= units(value) <= high
            and not UNSAFE.search(value))


def _items(value, low: int, high: int) -> bool:
    return isinstance(value, list) and low <= len(value) <= high and all(
        _line(item, 1, 90) for item in value)


def _columns(value) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(
        isinstance(c, dict) and set(c) == {"title", "items"} and _line(c["title"], 1, 40)
        and _items(c["items"], 1, 4) for c in value)


_CHECKS = {
    "title": (lambda v: _line(v, 3, 80), "a title of 3 to 80 characters"),
    "text": (lambda v: _line(v, 1, 240), "text of up to 240 characters"),
    "value": (lambda v: _line(v, 1, 24), "a large figure of up to 24 characters"),
    "items": (lambda v: _items(v, 2, 5), "a list of 2 to 5 lines, up to 90 characters each"),
    "columns": (_columns, "two columns, each with a title and 1 to 4 lines"),
}


def problems(slides) -> list[str]:
    if not isinstance(slides, list) or not LOW <= len(slides) <= HIGH:
        return [f"An article has {LOW} to {HIGH} slides, or none."]
    found = []
    titles = [s.get("title") if isinstance(s, dict) else None for s in slides]
    if len(set(map(str, titles))) < len(titles):
        found.append("Two slides have the same title.")
    for n, slide in enumerate(slides, 1):
        if not isinstance(slide, dict):
            found.append(f"Slide {n} is not a slide.")
            continue
        for key, value in slide.items():
            check, needs = _CHECKS.get(key, (lambda v: False, f"no \u201c{key}\u201d"))
            if not check(value):
                found.append(f"Slide {n} needs {needs}, without < > or \\.")
        if "title" not in slide:
            found.append(f"Slide {n} needs a title.")
        if not set(slide) & {"text", "value", "items", "columns"}:
            found.append(f"Slide {n} has only a title.")
    return found


def tidy(raw) -> list[dict]:
    """The model's slides with stray Markdown, empty fields and unknown keys removed."""
    def line(value) -> str:
        return " ".join(re.sub(r"\*\*|__|`", "", UNSAFE.sub(" ", str(value or ""))).split())

    def items(value) -> list[str]:
        return [line(v) for v in value if line(v)] if isinstance(value, list) else []

    out = []
    for slide in raw if isinstance(raw, list) else []:
        if not isinstance(slide, dict):
            continue
        columns = [{"title": line(c.get("title")), "items": items(c.get("items"))}
                   for c in slide.get("columns") or [] if isinstance(c, dict)] \
            if isinstance(slide.get("columns"), list) else []
        clean = {"title": line(slide.get("title")), "text": line(slide.get("text")),
                 "value": line(slide.get("value")), "items": items(slide.get("items")),
                 "columns": columns}
        out.append({k: v for k, v in clean.items() if v})
    return out


def words(slides) -> str:
    """Every word on the slides, for the checks that read the whole article."""
    lines = []
    for slide in slides or []:
        lines += [slide.get("title"), slide.get("value"), slide.get("text"),
                  *(slide.get("items") or [])]
        for column in slide.get("columns") or []:
            lines += [column["title"], *column["items"]]
    return "\n".join(line for line in lines if line)


def to_text(slides) -> str:
    blocks = []
    for slide in slides or []:
        lines = [f"# {slide.get('title', '')}"]
        lines += [f"= {slide['value']}"] if slide.get("value") else []
        lines += [slide["text"]] if slide.get("text") else []
        lines += [f"- {item}" for item in slide.get("items") or []]
        for column in slide.get("columns") or []:
            lines += [f"[{column['title']}]", *(f"- {item}" for item in column["items"])]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def from_text(text: str) -> list[dict]:
    slides: list[dict] = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        if line.startswith("#"):
            slides.append({"title": line.lstrip("#").strip()})
            continue
        if not slides:
            slides.append({"title": ""})
        slide = slides[-1]
        if line.startswith("="):
            slide["value"] = line[1:].strip()
        elif line.startswith("[") and line.endswith("]"):
            slide.setdefault("columns", []).append({"title": line[1:-1].strip(), "items": []})
        elif line.startswith("- "):
            home = slide["columns"][-1] if slide.get("columns") else slide
            home.setdefault("items", []).append(line[2:].strip())
        else:
            slide["text"] = f"{slide['text']} {line}" if slide.get("text") else line
    return slides
