"""The pictures in an article: charts, step diagrams and decision diagrams.

A picture is data. The website draws it (`src/lib/blog/figures.js` there), so nothing is uploaded,
the numbers can be checked against the text, and search engines read its description. `data/figures.js`
is an exact copy of that file, and the Blog page draws the preview with it.

    bars      amounts side by side              line      one to three series over the same labels
    flow      steps in order                    decision  questions, and what to do after a no

`problems` mirrors `figureProblems` there, which decides. The body holds `[[figure:id]]` on a line of
its own where a picture goes. A chart without a source carries the words "Example figures".

A reviewer edits them as plain text (`to_text` / `from_text`):

    # What costs take from one hundred trades
    id: fee-drag
    kind: bars
    unit: $
    alt: Bars for three fee tiers, from 40 to 200 dollars
    caption: The same strategy at three fee tiers.
    - Maker fee = 40
    - Taker fee = 100
"""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path

from . import blognews, compliance
from .blognews import UNSAFE
from .blogslides import _line

log = logging.getLogger(__name__)

MAX = 6
KINDS = {"bars": {"unit", "source"}, "line": {"unit", "source", "x"}, "flow": set(), "decision": {"end"}}
MARK = re.compile(r"\[\[figure:([a-z0-9-]*)\]\]")
_FIELDS = ("id", "kind", "unit", "source", "alt", "caption", "end")

SPEC = """Each figure is an object with `kind`, `title` (5 to 90 characters), `alt` (20 to 300 characters: what
the picture shows, for somebody who cannot see it), `caption` (10 to 240 characters: what to notice),
`section` (the exact text of the ## heading it belongs to) and `rows`:
- kind "bars": 2 to 8 rows {label (up to 50 characters), value (a number, zero or more)}, and `unit` ("$", "%" or a short word)
- kind "line": `x` (2 to 24 labels, up to 14 characters each), `unit`, and 1 to 3 rows {label (up to 40), values (one number per x)}
- kind "flow": 3 to 7 rows {label (up to 60), text (optional, up to 140)}, steps in order
- kind "decision": 2 to 5 rows {label (a yes-or-no question where yes is good, up to 90), text (what to do when the answer is no, up to 90)}, and `end` (what to do when every answer is yes, up to 90)"""


def script() -> str:
    """The website's drawing code, for the preview."""
    return (Path(__file__).parent / "data" / "figures.js").read_text(encoding="utf-8")


def _amount(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value) and abs(value) <= 1e12


def _rows(rows, low: int, high: int, keys: set, check) -> bool:
    return (isinstance(rows, list) and low <= len(rows) <= high
            and all(isinstance(r, dict) and set(r) <= keys and check(r) for r in rows)
            and len({r["label"] for r in rows}) == len(rows))


def _rows_ok(f: dict) -> bool:
    kind, rows = f["kind"], f.get("rows")
    if kind == "bars":
        return _rows(rows, 2, 8, {"label", "value"}, lambda r: _line(r.get("label"), 1, 50)
                     and _amount(r.get("value")) and r["value"] >= 0) and any(r["value"] > 0 for r in rows)
    if kind == "line":
        x = f.get("x")
        return (isinstance(x, list) and 2 <= len(x) <= 24 and all(_line(v, 1, 14) for v in x)
                and _rows(rows, 1, 3, {"label", "values"}, lambda r: _line(r.get("label"), 1, 40)
                          and isinstance(r.get("values"), list) and len(r["values"]) == len(x)
                          and all(map(_amount, r["values"]))))
    if kind == "flow":
        return _rows(rows, 3, 7, {"label", "text"}, lambda r: _line(r.get("label"), 1, 60)
                     and ("text" not in r or _line(r["text"], 1, 140)))
    return _line(f.get("end"), 1, 90) and _rows(
        rows, 2, 5, {"label", "text"}, lambda r: _line(r.get("label"), 1, 90) and _line(r.get("text"), 1, 90))


_NEEDS = {"bars": "2 to 8 lines like \u201c- Taker fee = 100\u201d",
          "line": "\u201cx:\u201d with 2 to 24 labels, and 1 to 3 lines with one number per label",
          "flow": "3 to 7 steps like \u201c- Check the limits = What happens there\u201d",
          "decision": "2 to 5 lines like \u201c- Are fees included? = Add them\u201d, and \u201cend:\u201d"}


def problems(figures, body: str, sources=None) -> list[str]:
    marks = MARK.findall(body)
    # In a block of code, fenced or indented, it is code.
    text = re.sub(r"^ {0,3}(`{3,}|~{3,}).*?^ {0,3}\1", "code", body, flags=re.S | re.M)
    placed = {m[1] for block in re.split(r"\n\s*\n", text)
              if not re.match(r"\n*(?: {4}|\t)", block) and (m := MARK.fullmatch(block.strip()))}
    if figures is None:
        return ["The text has a place for a picture that does not exist."] if marks else []
    if not isinstance(figures, list) or not 1 <= len(figures) <= MAX:
        return [f"An article has 1 to {MAX} pictures, or none."]
    publishers = [s.get("publisher") for s in sources or [] if isinstance(s, dict)]
    ids = [f.get("id") if isinstance(f, dict) else None for f in figures]
    found = ["Two pictures have the same id."] if len(set(map(str, ids))) < len(ids) else []
    for n, f in enumerate(figures, 1):
        if not isinstance(f, dict) or str(f.get("kind")) not in KINDS:
            found.append(f"Picture {n} needs a kind: {', '.join(KINDS)}.")
            continue
        checks = {"id": (isinstance(f.get("id"), str) and len(f["id"]) <= 40
                         and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", f["id"]), "an id in lowercase words with hyphens"),
                  "title": (_line(f.get("title"), 5, 90), "a title of 5 to 90 characters"),
                  "alt": (_line(f.get("alt"), 20, 300), "a description (alt) of 20 to 300 characters"),
                  "caption": (_line(f.get("caption"), 10, 240), "a caption of 10 to 240 characters"),
                  "rows": (_rows_ok(f), _NEEDS[f["kind"]])}
        found += [f"Picture {n} needs {needs}." for ok, needs in checks.values() if not ok]
        if "unit" in f and not _line(f["unit"], 1, 12):
            found.append(f"The unit of picture {n} is longer than 12 characters.")
        if "source" in f and f["source"] not in publishers:
            found.append(f"The source of picture {n} is not one of the article\u2019s sources.")
        extra = set(f) - {"kind", *checks} - KINDS[f["kind"]]
        found += [f"Picture {n} has \u201c{k}\u201d, which this kind does not use." for k in sorted(extra)]
        if str(f.get("id")) not in placed:
            found.append(f"Put [[figure:{f.get('id')}]] on a line of its own where picture {n} belongs.")
    if len(marks) > len(set(marks)):
        found.append("A picture is placed twice.")
    if any(m not in ids for m in marks):
        found.append("The text has a place for a picture that does not exist.")
    if any(m not in placed for m in marks):
        found.append("A [[figure:\u2026]] line needs an empty line above and below it.")
    return found


def _say(value) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".") if isinstance(value, float) else str(value)


def words(figures) -> str:
    """Every word in the pictures, for the checks that read the whole article."""
    out: list[str] = []
    for f in figures if isinstance(figures, list) else []:
        if isinstance(f, dict):
            out += [str(f[k]) for k in ("title", "alt", "caption", "end") if f.get(k)]
            out += [" ".join(str(r[k]) for k in ("label", "text") if r.get(k))
                    for r in f.get("rows") or [] if isinstance(r, dict)]
    return "\n".join(out)


def strip(body: str) -> str:
    """The text without the places for pictures."""
    return re.sub(r"\n{3,}", "\n\n", MARK.sub("", body)).strip()


# ---------------------------------------------------------------------------------------------
# making them
# ---------------------------------------------------------------------------------------------

def tidy(raw) -> list[tuple[dict, str]]:
    """The model's figures with unknown keys and stray Markdown removed, each with its section."""
    def line(value) -> str:
        return " ".join(re.sub(r"\*\*|__|`", "", UNSAFE.sub(" ", str(value if value is not None else ""))).split())

    out: list[tuple[dict, str]] = []
    ids: set[str] = set()
    for f in raw if isinstance(raw, list) else []:
        if not isinstance(f, dict) or str(f.get("kind")) not in KINDS:
            continue
        kind = f["kind"]
        clean = {"kind": kind, **{k: line(f.get(k)) for k in ("title", "alt", "caption")}}
        slug = "-".join(re.findall(r"[a-z0-9]+", clean["title"].lower())[:5])[:36].strip("-") or "figure"
        name, n = slug, 2
        while name in ids:
            name, n = f"{slug}-{n}", n + 1
        ids.add(name)
        clean["id"] = name
        clean.update({k: line(f[k]) for k in KINDS[kind] - {"x"} if line(f.get(k))})
        if kind == "line":
            clean["x"] = [line(v) for v in f.get("x") or []] if isinstance(f.get("x"), list) else []
        keep = {"bars": "value", "line": "values"}.get(kind, "text")
        clean["rows"] = [{"label": line(r.get("label")),
                          **({keep: r[keep] if keep != "text" else line(r[keep])} if r.get(keep) not in (None, "") else {})}
                         for r in f.get("rows") or [] if isinstance(r, dict)]
        out.append((clean, line(f.get("section"))))
    return out


def unsupported(figure: dict, text: str, facts: list[dict] | None = None) -> list[str]:
    """Figures in the picture that its text does not have, or, with a source, that the source's
    checked facts do not have. Of a series only the first and last value can be looked up."""
    amounts = [r["value"] for r in figure["rows"]] if figure["kind"] == "bars" else \
        [v for r in figure["rows"] for v in (r["values"][0], r["values"][-1])] if figure["kind"] == "line" else []
    numbers = " ".join(_say(abs(v)) for v in amounts)
    if figure.get("source"):
        text = " ".join(f["quote"] for f in facts or [] if f["publisher"] == figure["source"])
        return blognews.unsupported(numbers, text)
    return blognews.unsupported(f"{numbers} {words([figure])}", text)


def place(body: str, figure_id: str, section: str) -> str | None:
    """The body with the picture at the end of its section, or None when there is no such section."""
    blocks = re.split(r"\n\s*\n", body)
    wanted = " ".join(section.lstrip("# ").lower().split())
    start = next((i for i, b in enumerate(blocks) if b.startswith("## ")
                  and " ".join(b.split("\n")[0][3:].lower().split()) == wanted), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(blocks)) if re.match(r"#{2,4} ", blocks[i])), len(blocks))
    if end == start + 1 or MARK.fullmatch(blocks[end - 1].strip()):
        return None
    return "\n\n".join([*blocks[:end], f"[[figure:{figure_id}]]", *blocks[end:]])


def make(title: str, body: str, *, count: str, facts: list[dict] | None = None,
         sources: list[dict] | None = None) -> tuple[list[dict], str]:
    """Pictures from the finished text, and the text with their places. Never fails the article: a
    picture that breaks a rule is asked for once more and then left out."""
    from . import llm
    body = strip(body)
    risk = body.find(compliance.ASCI_FULL.split(".")[0])
    text, notice = (body[:risk].rstrip(), body[risk:]) if risk > 0 else (body, "")
    named = [s["publisher"] for s in sources or []]
    figures: list[dict] = []
    wrong: list[str] = []
    for _ in range(2):
        try:
            reply = llm.complete_json(
                f"""Choose the {count} places in this article where a picture explains better than words, and
describe the pictures. They are drawn for you from the data.
{SPEC}
- Different sections and at least two different kinds. No picture that only repeats a sentence.
- Every number has to be in the article already. For a line, its first and last values do.
- A chart is an example and is labelled as one{f", unless every number comes from one of these: {', '.join(named)}. Then give `source` with that name" if named else ""}.
- Never a chart of a profit or an equity curve that only rises. No Markdown, no < or >.
{"These were refused: " + " ".join(wrong) if wrong else ""}
<article>
{title}

{text}
</article>

JSON key: figures (a list).""", max_tokens=4000, task="carousel")
        except Exception:  # noqa: BLE001
            log.exception("blog figures failed for %r", title[:80])
            break
        wrong = []
        for figure, section in tidy(reply.get("figures")):
            if len(figures) == MAX - 1 or figure["title"] in {f["title"] for f in figures}:
                continue
            figure["id"] = figure["id"] if figure["id"] not in {f["id"] for f in figures} \
                else f"{figure['id'][:36].strip('-')}-b"
            bad = [p for p in problems([figure], f"[[figure:{figure['id']}]]", sources)]
            missing = [] if bad else unsupported(figure, f"{title} {text}", facts)
            bad += [f"These numbers are not in the text: {', '.join(missing[:5])}."] if missing else []
            bad += [f"Do not write \u201c{hit['match']}\u201d."
                    for hit in compliance.check(words([figure]), "blog", "content").blocking]
            placed = None if bad else place(text, figure["id"], section)
            if placed is None:
                wrong.append(f"\u201c{figure['title'][:60]}\u201d: " + (" ".join(bad) or "no such section, or it has a picture."))
                continue
            text, figures = placed, [*figures, figure]
        if len(figures) >= 2 or not wrong:
            break
    return figures, f"{text}\n\n{notice}".strip()


# ---------------------------------------------------------------------------------------------
# editing them
# ---------------------------------------------------------------------------------------------

def to_text(figures) -> str:
    blocks = []
    for f in figures or []:
        lines = [f"# {f.get('title', '')}", *(f"{k}: {f[k]}" for k in _FIELDS if f.get(k))]
        lines += [f"x: {' | '.join(map(str, f['x']))}"] if f.get("x") else []
        for r in f.get("rows") or []:
            value = " | ".join(map(_say, r["values"])) if "values" in r else \
                _say(r["value"]) if "value" in r else r.get("text", "")
            lines.append(f"- {r.get('label', '')}" + (f" = {value}" if value != "" else ""))
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _number(text: str):
    try:
        value = float(text.replace(",", ""))
    except ValueError:
        return text
    return int(value) if value.is_integer() and abs(value) < 1e15 else value


def from_text(text: str) -> list[dict]:
    figures: list[dict] = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if line.startswith("#"):
            figures.append({"title": line.lstrip("#").strip(), "rows": []})
            continue
        if not line or not figures:
            continue
        figure = figures[-1]
        key, colon, value = line.partition(":")
        if line.startswith("- "):
            # The last " = " divides, because a question may contain one.
            label, equals, amount = line[2:].rpartition(" = ")
            row = {"label": (label if equals else amount).strip()}
            if equals and figure.get("kind") == "bars":
                row["value"] = _number(amount)
            elif equals and figure.get("kind") == "line":
                row["values"] = [_number(v.strip()) for v in amount.split("|")]
            elif equals:
                row["text"] = amount.strip()
            figure["rows"].append(row)
        elif colon and key.strip().lower() == "x":
            figure["x"] = [v.strip() for v in value.split("|")]
        elif colon and key.strip().lower() in _FIELDS and value.strip():
            figure[key.strip().lower()] = value.strip()
    return figures
