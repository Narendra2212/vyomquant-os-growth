#!/usr/bin/env python3
"""Capture the pinned version of every Growth OS product, before any tree is removed.

Task 2.1 of the `unified-platform-integration` spec. Serves R10.6 (every registry entry
records a pinned version or commit reference) and R10.7 (the README documents how to
obtain each product at that version).

THIS SCRIPT ONLY EVER READS.
It lists each tree's top-level directory, opens a fixed allow-list of manifest filenames
for reading, and runs one read-only `git rev-parse` per tree. It never writes into, moves,
deletes or `git`-mutates a vendored tree. Because the filenames it may open are a closed
list (`_MANIFESTS` plus a `CHANGELOG`), it cannot read `.env` -- several trees ship one --
and it never reads, echoes or logs an environment value. Observation is its entire job.
The only thing it writes is the report, and only to the optional output path given on the
command line.

WHY IT MUST RUN NOW
Later tasks (task 18) remove the eighteen vendored product trees from the working tree and
from git tracking, and this repository cannot re-download them. Once a tree is gone its
version cannot be read. Run this while every tree is still present; task 2.2 commits the
output to `docs/pinned-versions.md`, and task 4.3 copies the versions into
`growth_api/app/registry.py` verbatim.

THE FOUR-STEP LOOKUP, applied per tree, stopping at the first step that yields a value:

  1. git       `.git` present in the tree -> `git -C <tree> rev-parse HEAD` (full sha).
  2. manifest  the first ecosystem manifest in the tree root that declares a usable
               version: package.json, pyproject.toml / setup.py, composer.json, go.mod,
               VERSION, project.clj / deps.edn. A manifest that exists without declaring
               a version is a miss, not a value, so the lookup continues.
  3. changelog the newest version string in the tree's CHANGELOG (see
               `_changelog_version` for the heuristic and its known failure mode).
  4. UNPINNED  the literal string. `validate_registry` rejects `UNPINNED` by design, so an
               omission cannot silently ship; task 2.2 escalates every such row to the
               user rather than shipping it (design.md, Open Question 5).

Before step 1 the real tree root is located: most trees here were unpacked from a release
zip and sit one level down inside a same-named wrapper directory
(`listmonk-master/listmonk-master/`), while others are flat (`activepieces-main/`). See
`_resolve_tree_root`. That is not a lookup step -- it is finding the directory the four
steps then read -- and every reported source path names the resolved directory, so a
reviewer sees exactly which one was inspected.

Chatwoot has no vendored tree. It is recorded with `vendored_dir = external` and stays
`UNPINNED` unless its upstream release version is supplied with `--chatwoot-version`.
This script never invents a Chatwoot version, and never invents one for any other tree.

DESIGN CONSTRAINTS
- Standard library only, and no import from `growth_api`: the registry does not exist yet
  (task 4.2 builds it, task 4.3 consumes this output).
- No recursive traversal. The eighteen trees are enormous and recursive globbing from the
  repository root times out. Only a handful of top-level listings are read per tree;
  subdirectories are never walked.
- Subprocess calls pass argument lists, never shell strings, so a directory name such as
  `mautic-7.x` cannot be misparsed, and carry a timeout so a wedged git cannot hang the run.
- Files are read as UTF-8 with `errors="replace"` and a byte cap; several trees hold files
  that are not clean UTF-8, and some changelogs are very large.
- Per-tree failures are isolated. One unreadable tree yields an `UNPINNED` row recording
  the reason; the other seventeen results survive.

USAGE
    python scripts/capture_pinned_versions.py
    python scripts/capture_pinned_versions.py docs/pinned-versions.md
    python scripts/capture_pinned_versions.py --chatwoot-version v3.16.0

Exit status: 0 when the capture completes (an `UNPINNED` row is a legitimate outcome for
task 2.2 to escalate, not a script failure), 1 when the report cannot be written, 2 when
the product table itself fails its self-check.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Rejected by `validate_registry` by design (design.md, rule 3), so a missing version
#: cannot reach production unnoticed.
UNPINNED = "UNPINNED"

#: `vendored_dir` value for a product with no local copy (Open Question 6: Chatwoot).
EXTERNAL = "external"

#: Bytes read from the head of a CHANGELOG. Some of these changelogs are megabytes long.
CHANGELOG_READ_BYTES = 64 * 1024

#: Lines inspected from that head.
CHANGELOG_MAX_LINES = 500

#: Bytes read from a manifest. Generous for a manifest, bounded against a pathological file.
MANIFEST_READ_BYTES = 512 * 1024

#: Seconds allowed for the one `git rev-parse` per tree.
GIT_TIMEOUT_SECONDS = 20

#: Wrapper directories descended through at most (see `_resolve_tree_root`).
MAX_WRAPPER_DEPTH = 2

#: The census this capture must report (requirements.md: eighteen Vendored_Trees, plus
#: external-only Chatwoot). Task 2.2's acceptance check is nineteen rows.
EXPECTED_PRODUCTS = 19
EXPECTED_TREES = 18


@dataclass(frozen=True)
class Product:
    """One of the nineteen products: a registry key and where to read its version."""

    key: str
    label: str
    vendored_dir: str  # directory name at the repository root, or EXTERNAL


#: The nineteen products: the eighteen vendored trees plus external-only Chatwoot
#: (requirements.md, Vendored_Tree / First_Batch / Backlog_Twelve). Keys match the registry
#: key pattern `^[a-z][a-z0-9_]*$`; the seven First_Batch keys match the connector keys
#: already in `growth_api/app/integrations.py` so task 4.3 can line the rows up directly.
PRODUCTS: tuple[Product, ...] = (
    Product("activepieces", "Activepieces", "activepieces-main"),
    Product("analytics", "analytics-master", "analytics-master"),
    Product("chatwoot", "Chatwoot", EXTERNAL),
    Product("glitchtip", "GlitchTip", "glitchtip-master"),
    Product("listmonk", "listmonk", "listmonk-master"),
    Product("mautic", "Mautic", "mautic-7.x"),
    Product("metabase", "Metabase", "metabase-master"),
    Product("n8n", "n8n", "n8n"),
    Product("novu", "Novu", "novu-next"),
    Product("openenrich", "OpenEnrich", "openenrich-main"),
    Product("otel_collector", "OpenTelemetry Collector", "opentelemetry-collector-main"),
    Product("posthog", "PostHog", "posthog-master"),
    Product("postiz", "Postiz", "postiz-app-main"),
    Product("postmill", "Postmill", "postmill-app-main"),
    Product("sentry", "Sentry", "sentry-master"),
    Product("temporal", "Temporal", "temporal-main"),
    Product("twenty", "Twenty CRM", "twenty-main"),
    Product("uptime_kuma", "Uptime Kuma", "uptime-kuma-master"),
    Product("windmill", "Windmill", "windmill-main"),
)

STEP_SUPPLIED = (0, "supplied")
STEP_GIT = (1, "git")
STEP_MANIFEST = (2, "manifest")
STEP_CHANGELOG = (3, "changelog")
STEP_UNPINNED = (4, "unpinned")

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def product_table_problems() -> list[str]:
    """Self-check the product table, so a typo cannot reach task 4.3 as a silent gap."""
    problems: list[str] = []
    keys = [p.key for p in PRODUCTS]
    if len(PRODUCTS) != EXPECTED_PRODUCTS:
        problems.append(f"expected {EXPECTED_PRODUCTS} products, found {len(PRODUCTS)}")
    if len(set(keys)) != len(keys):
        duplicates = sorted({k for k in keys if keys.count(k) > 1})
        problems.append("duplicate keys: " + ", ".join(duplicates))
    for key in keys:
        if not _KEY_RE.match(key):
            problems.append(f"key '{key}' does not match ^[a-z][a-z0-9_]*$")
    trees = [p.vendored_dir for p in PRODUCTS if p.vendored_dir != EXTERNAL]
    if len(set(trees)) != len(trees):
        duplicates = sorted({t for t in trees if trees.count(t) > 1})
        problems.append("duplicate vendored dirs: " + ", ".join(duplicates))
    if len(trees) != EXPECTED_TREES:
        problems.append(f"expected {EXPECTED_TREES} vendored trees, found {len(trees)}")
    return problems


@dataclass(frozen=True)
class Result:
    """One report row: a product, its version, and where the version came from."""

    product: Product
    version: str
    step_no: int
    step_name: str
    source: str  # the exact file or command a reviewer re-reads to check the value
    note: str = ""  # why earlier steps missed, a caution, or why the row is UNPINNED

    @property
    def resolved(self) -> bool:
        return self.version != UNPINNED


# ---------------------------------------------------------------------------
# Low-level readers. Every one of these is read-only and never raises.
# ---------------------------------------------------------------------------


def _read_text(path: str, limit: int) -> str | None:
    """Read at most `limit` bytes of `path` as UTF-8, replacing undecodable bytes.

    Returns None when the file cannot be read at all. Several vendored trees hold files
    that are not clean UTF-8, so decoding never raises.
    """
    try:
        with open(path, "rb") as handle:
            raw = handle.read(limit)
    except OSError:
        return None
    return raw.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class Listing:
    """A tree's top-level directory listing. One level only; never a recursive walk."""

    #: casefolded entry name -> the name as it appears on disk
    names: dict[str, str]

    def actual(self, name: str) -> str | None:
        return self.names.get(name.casefold())

    def has(self, name: str) -> bool:
        return name.casefold() in self.names


def _list_top_level(tree: str) -> Listing | None:
    """List `tree`'s immediate children. Returns None when the directory is unreadable.

    Deliberately not recursive: the vendored trees are large enough that walking them
    times out, and nothing below the resolved tree root is needed.
    """
    names: dict[str, str] = {}
    try:
        with os.scandir(tree) as entries:
            for entry in entries:
                names[entry.name.casefold()] = entry.name
    except OSError:
        return None
    return Listing(names)


def _rel(path: str, root: str) -> str:
    """`path` relative to the repository root, with forward slashes, for the report."""
    try:
        relative = os.path.relpath(path, root)
    except ValueError:  # different drive on Windows
        relative = path
    return relative.replace(os.sep, "/")


# ---------------------------------------------------------------------------
# Tree-root resolution (not a lookup step: this finds the directory the steps read)
# ---------------------------------------------------------------------------


def _resolve_tree_root(tree: str, listing: Listing) -> tuple[str, Listing, list[str]]:
    """Return (resolved root, its listing, the wrapper names descended through).

    Most trees in this repository were unpacked from a release zip and the product sits one
    level down inside a same-named wrapper directory: `listmonk-master/listmonk-master/`
    holds the `go.mod`, while `listmonk-master/` holds nothing but that one directory.
    Others -- `activepieces-main/` -- are flat. Without this, fifteen of the eighteen trees
    would report `UNPINNED` because of a packaging artefact rather than a real absence,
    which would make task 2.2's escalation meaningless.

    The descent is conservative, so it cannot wander off into a subdirectory that merely
    happens to be first: it moves only when the current directory holds exactly one entry,
    that entry is a directory, and the current directory carries no root marker (`.git`, a
    manifest or a CHANGELOG) of its own. It descends at most `MAX_WRAPPER_DEPTH` times, and
    the hops are reported, so every value can be traced to the directory it came from.
    """
    path, current, hops = tree, listing, []
    for _ in range(MAX_WRAPPER_DEPTH):
        if _has_root_marker(current):
            break
        children = list(current.names.values())
        if len(children) != 1:
            break
        candidate = os.path.join(path, children[0])
        if not os.path.isdir(candidate):
            break
        nested = _list_top_level(candidate)
        if nested is None:
            break
        path, current = candidate, nested
        hops.append(children[0])
    return path, current, hops


def _has_root_marker(listing: Listing) -> bool:
    """True when this directory looks like the product tree root itself."""
    if listing.has(".git"):
        return True
    if any(listing.has(name) for name, _reader, _caution in _MANIFESTS):
        return True
    return bool(_changelog_names(listing))


# ---------------------------------------------------------------------------
# Step 1: git
# ---------------------------------------------------------------------------

_SHA_RE = re.compile(r"\A[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")  # sha1, or sha256 repositories


def _git_head(tree: str, root: str) -> tuple[str | None, str]:
    """Return (full sha, "") for `tree`'s own git HEAD, or (None, reason).

    Gated by the caller on a `.git` entry inside the tree, because without that gate
    `git -C <tree> rev-parse HEAD` would climb to the enclosing Growth OS repository and
    report *its* commit as the product's version. Two further defences against that
    silently wrong value:

    - GIT_CEILING_DIRECTORIES stops git's upward search at the repository root, so a tree
      whose `.git` is corrupt cannot resolve to the outer repository.
    - `--show-toplevel` is requested in the same call and compared against the tree path;
      a mismatch is treated as a miss and the lookup falls through to step 2.

    `rev-parse` is read-only. Any failure (git absent from PATH, not a valid repository,
    an unborn HEAD, a timeout) returns a reason so the caller can continue to step 2.
    """
    env = dict(os.environ)
    # Separator is ';' on Windows and ':' on POSIX, which os.pathsep matches.
    ceiling = os.path.abspath(root)
    existing = env.get("GIT_CEILING_DIRECTORIES")
    env["GIT_CEILING_DIRECTORIES"] = (
        ceiling + os.pathsep + existing if existing else ceiling
    )

    argv = ["git", "-C", tree, "rev-parse", "--show-toplevel", "HEAD"]
    try:
        completed = subprocess.run(  # noqa: S603 - argument list, never a shell string
            argv,
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
            env=env,
            shell=False,
        )
    except FileNotFoundError:
        return None, "git is not on PATH"
    except subprocess.TimeoutExpired:
        return None, f"git rev-parse timed out after {GIT_TIMEOUT_SECONDS}s"
    except OSError as exc:
        return None, f"git rev-parse failed: {type(exc).__name__}"

    if completed.returncode != 0:
        return None, f"git rev-parse exited {completed.returncode}"

    lines = [
        line.strip()
        for line in completed.stdout.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    if len(lines) < 2:
        return None, "git rev-parse returned an unexpected result"

    toplevel, sha = lines[0], lines[-1]
    if not _SHA_RE.match(sha):
        return None, "git HEAD is not a full commit sha"

    try:
        same_tree = os.path.normcase(os.path.realpath(toplevel)) == os.path.normcase(
            os.path.realpath(tree)
        )
    except OSError:
        same_tree = False
    if not same_tree:
        # The sha belongs to some other repository, so it is not this product's version.
        return None, "git toplevel is not the tree itself"

    return sha, ""


# ---------------------------------------------------------------------------
# Step 2: ecosystem manifests
# ---------------------------------------------------------------------------

#: A version token: 1.2, 1.2.3, v5.0.3, 2024.01.1, 1.2.3-beta.1, 25.1.0+build.
_VERSION_RE = re.compile(r"v?\d+\.\d+(?:\.\d+)*(?:[-+.][0-9A-Za-z][0-9A-Za-z.+-]*)?")


def _plausible_version(value: str) -> str | None:
    """Accept a trimmed version-looking string, reject prose, placeholders and templates."""
    text = value.strip().strip("\"'").strip()
    if not text or len(text) > 80 or "\n" in text:
        return None
    # Unresolved template or variable reference, e.g. ${VERSION} or 0.0.0-use.local.
    if any(ch in text for ch in "${}@"):
        return None
    if text.casefold() in {"0.0.0", "0.0.0-development", "unversioned", "unreleased"}:
        return None
    return text if _VERSION_RE.fullmatch(text) else None


def _json_version(path: str) -> str | None:
    """`version` out of a JSON manifest (package.json, composer.json)."""
    text = _read_text(path, MANIFEST_READ_BYTES)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("version")
    return _plausible_version(value) if isinstance(value, str) else None


def _pyproject_version(path: str) -> str | None:
    """`project.version` or `tool.poetry.version` out of pyproject.toml."""
    text = _read_text(path, MANIFEST_READ_BYTES)
    if text is None:
        return None

    try:  # tomllib is standard library from 3.11; fall back to a regex below.
        import tomllib
    except ImportError:
        tomllib = None  # type: ignore[assignment]

    if tomllib is not None:
        try:
            data = tomllib.loads(text)
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            project = data.get("project")
            if isinstance(project, dict):
                value = project.get("version")
                if isinstance(value, str):
                    plausible = _plausible_version(value)
                    if plausible:
                        return plausible
            poetry = data.get("tool", {})
            poetry = poetry.get("poetry") if isinstance(poetry, dict) else None
            if isinstance(poetry, dict):
                value = poetry.get("version")
                if isinstance(value, str):
                    plausible = _plausible_version(value)
                    if plausible:
                        return plausible
            return None  # parsed cleanly and declares no usable version

    # Fallback for a pre-3.11 interpreter, or a pyproject.toml that will not parse: the
    # first `version = "x"` under a [project] or [tool.poetry] table.
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section = stripped[1:-1].strip()
            continue
        if section not in {"project", "tool.poetry"}:
            continue
        match = re.match(r"version\s*=\s*(.+)$", stripped)
        if match:
            plausible = _plausible_version(match.group(1).split("#")[0])
            if plausible:
                return plausible
    return None


def _setup_py_version(path: str) -> str | None:
    """A `version="x"` argument out of setup.py, parsed conservatively.

    The file is never executed. Only a directly quoted literal counts; a computed value
    such as `version=get_version()` is a miss, so the lookup continues.
    """
    text = _read_text(path, MANIFEST_READ_BYTES)
    if text is None:
        return None
    for match in re.finditer(
        r"""(?<![\w.])version\s*=\s*(['"])(?P<value>[^'"\n]{1,80})\1""", text
    ):
        plausible = _plausible_version(match.group("value"))
        if plausible:
            return plausible
    return None


def _go_mod_version(path: str) -> str | None:
    """The module version declared in go.mod, which is only ever its major suffix.

    A go.mod does not state the module's own release version. The one version a module
    declares about itself is the major-version suffix of its module path
    (`module example.com/x/v2` -> `v2`). The `go` directive is deliberately ignored: that
    is the toolchain language version, not the product's version. A value from here is a
    weak pin, so the row carries a caution for the reviewer.
    """
    text = _read_text(path, MANIFEST_READ_BYTES)
    if text is None:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("module"):
            continue
        parts = stripped.split()
        if len(parts) < 2:
            return None
        module_path = parts[1].strip("\"'")
        tail = module_path.rsplit("/", 1)[-1]
        if re.fullmatch(r"v[1-9]\d*", tail):
            return tail
        return None
    return None


def _version_file_version(path: str) -> str | None:
    """The trimmed contents of a VERSION file."""
    text = _read_text(path, 4096)
    if text is None:
        return None
    for line in text.splitlines():
        if line.strip():
            return _plausible_version(line)
    return None


def _project_clj_version(path: str) -> str | None:
    """The version in `(defproject name "1.2.3" ...)`."""
    text = _read_text(path, MANIFEST_READ_BYTES)
    if text is None:
        return None
    match = re.search(
        r"""\(\s*defproject\s+[^\s()]+\s+(['"])(?P<value>[^'"\n]{1,80})\1""", text
    )
    return _plausible_version(match.group("value")) if match else None


def _deps_edn_version(path: str) -> str | None:
    """A `:version "x"` entry in deps.edn.

    deps.edn has no standard key for the project's own version, so only an explicit
    `:version` (or `:mvn/version` at the top level) counts; anything else is a miss.
    """
    text = _read_text(path, MANIFEST_READ_BYTES)
    if text is None:
        return None
    match = re.search(r""":(?:mvn/)?version\s+(['"])(?P<value>[^'"\n]{1,80})\1""", text)
    return _plausible_version(match.group("value")) if match else None


_GO_MOD_CAUTION = (
    "go.mod declares a major-version suffix, not a release version: weak pin, "
    "confirm against the upstream release"
)

#: The closed allow-list of manifest filenames this script may open, in the order
#: requirements/design give them. The first one that exists *and* declares a usable version
#: wins; one that exists without a version is a miss. Each entry carries an optional
#: caution recorded on the row when that manifest supplies the value.
_MANIFESTS: tuple[tuple[str, Callable[[str], str | None], str], ...] = (
    ("package.json", _json_version, ""),
    ("pyproject.toml", _pyproject_version, ""),
    ("setup.py", _setup_py_version, ""),
    ("composer.json", _json_version, ""),
    ("go.mod", _go_mod_version, _GO_MOD_CAUTION),
    ("VERSION", _version_file_version, ""),
    ("project.clj", _project_clj_version, ""),
    ("deps.edn", _deps_edn_version, ""),
)


def _manifest_version(tree: str, listing: Listing) -> tuple[str | None, str, str]:
    """Return (version, manifest filename, note) from the tree's top-level manifests.

    On a hit the note carries that manifest's caution, if it has one; on a miss it records
    which manifests were present but silent, so the reviewer can see what was inspected.
    """
    seen_without_version: list[str] = []
    for candidate, reader, caution in _MANIFESTS:
        actual = listing.actual(candidate)
        if actual is None:
            continue
        path = os.path.join(tree, actual)
        try:
            version = reader(path)
        except Exception as exc:  # one malformed manifest must not end the run
            seen_without_version.append(f"{actual} ({type(exc).__name__})")
            continue
        if version:
            return version, actual, caution
        seen_without_version.append(actual)
    if seen_without_version:
        return None, "", "no version in " + ", ".join(seen_without_version)
    return None, "", "no ecosystem manifest in the tree root"


# ---------------------------------------------------------------------------
# Step 3: changelog
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(
    r"\b(unreleased|upcoming|nightly|wip|tbd|to\s*be\s*released|in\s*progress)\b",
    re.IGNORECASE,
)

_DECORATION = "#*-=~_\u2022\u00b7 \t"


def _changelog_names(listing: Listing) -> list[str]:
    """Changelog files in this directory, best candidate first.

    `CHANGELOG` with any common extension and any case, plus `CHANGES`. Ordered so an
    undecorated `CHANGELOG.md` beats an archived `CHANGELOG-0.x.md`: plain stem first, then
    shortest name, then alphabetical. Plain lexical order would pick the archive, because
    `-` sorts before `.`, and the archive's newest entry is years stale.
    """
    candidates = [
        name
        for key, name in listing.names.items()
        if key.startswith("changelog") or key.startswith("changes")
    ]

    def rank(name: str) -> tuple[int, int, str]:
        stem = os.path.splitext(name)[0].casefold()
        return (0 if stem in {"changelog", "changes"} else 1, len(name), name.casefold())

    return sorted(candidates, key=rank)


def _changelog_heading_version(line: str) -> str | None:
    """Return the version a changelog *release heading* announces, else None.

    The heuristic, stated explicitly because a changelog's newest entry is not always its
    first line: strip heading decoration (`#`, `*`, `-`, bullets) and a leading
    `Version`/`Release` word, then require a version token **anchored at the start** of what
    remains, on a line short enough to be a heading rather than prose. That matches the
    common forms -- `## [1.2.3] - 2024-01-01`, `## v5.0.3`, `1.2.3 (2024-01-01)`,
    `Release 25.1.0` -- while rejecting a version merely mentioned inside a sentence, and
    skipping an `Unreleased` section, which is not a pinned version.
    """
    stripped = line.strip()
    if not stripped or len(stripped) > 120:
        return None
    if _PLACEHOLDER_RE.search(stripped):
        return None
    text = stripped.lstrip(_DECORATION)
    text = re.sub(r"^\[?\s*(?:version|release|rel\.?)\s*[:\-]?\s*", "", text, flags=re.I)
    text = text.lstrip("[(<{ \t")
    match = _VERSION_RE.match(text)
    if not match:
        return None
    return _plausible_version(match.group(0))


def _changelog_version(tree: str, listing: Listing) -> tuple[str | None, str, str]:
    """Return (version, changelog filename, note) from the head of the tree's CHANGELOG.

    Only the first `CHANGELOG_READ_BYTES` are read and only the first
    `CHANGELOG_MAX_LINES` lines inspected, because some of these changelogs are very large.
    The first release heading in that window is taken as the newest version, since
    effectively every changelog in these trees is reverse-chronological.

    Known failure mode, and both why this step ranks below git and the manifests and why the
    source file is named on the row: a changelog written oldest-first would yield its
    *oldest* version here. The report names the file and the heading's version so a reviewer
    can check the value against its source without re-running this script.
    """
    candidates = _changelog_names(listing)
    if not candidates:
        return None, "", "no CHANGELOG in the tree root"

    for name in candidates:
        text = _read_text(os.path.join(tree, name), CHANGELOG_READ_BYTES)
        if text is None:
            continue
        for line in text.splitlines()[:CHANGELOG_MAX_LINES]:
            version = _changelog_heading_version(line)
            if version:
                return version, name, "newest heading in a reverse-chronological changelog"
    return (
        None,
        "",
        f"no release heading in the first {CHANGELOG_READ_BYTES // 1024}KiB of "
        + ", ".join(candidates),
    )


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _joined(notes: list[str], extra: str = "") -> str:
    parts = [n for n in (*notes, extra) if n]
    return "; ".join(parts)


def resolve(product: Product, root: str, chatwoot_version: str | None = None) -> Result:
    """Apply the four-step lookup to one product. Never raises."""
    if product.vendored_dir == EXTERNAL:
        # Chatwoot: no tree to read. The version comes from its upstream release or the row
        # stays escalated. Nothing is invented here.
        if chatwoot_version:
            return Result(
                product,
                chatwoot_version.strip(),
                *STEP_SUPPLIED,
                source="upstream release, passed with --chatwoot-version",
                note="external product: no vendored tree exists to read (Open Question 6)",
            )
        return Result(
            product,
            UNPINNED,
            *STEP_UNPINNED,
            source="none: no vendored tree",
            note=(
                "external product: version must be supplied from the upstream release "
                "(github.com/chatwoot/chatwoot); ESCALATE per task 2.2"
            ),
        )

    tree = os.path.join(root, product.vendored_dir)
    notes: list[str] = []
    try:
        if not os.path.isdir(tree):
            return Result(
                product,
                UNPINNED,
                *STEP_UNPINNED,
                source=f"{product.vendored_dir}/ (absent)",
                note="vendored tree not found at the repository root; ESCALATE",
            )

        listing = _list_top_level(tree)
        if listing is None:
            return Result(
                product,
                UNPINNED,
                *STEP_UNPINNED,
                source=f"{product.vendored_dir}/",
                note="tree directory could not be listed; ESCALATE",
            )

        # Locate the real tree root before applying the lookup (release-zip wrapper dirs).
        tree, listing, hops = _resolve_tree_root(tree, listing)
        prefix = _rel(tree, root)
        if hops:
            notes.append("tree root is one level down: " + "/".join(hops))

        # Step 1: git.
        if listing.has(".git"):
            sha, reason = _git_head(tree, root)
            if sha:
                return Result(
                    product,
                    sha,
                    *STEP_GIT,
                    source=f"git -C {prefix} rev-parse HEAD",
                    note=_joined(notes),
                )
            notes.append(f"step 1: {reason}")
        else:
            notes.append("step 1: no .git in the tree")

        # Step 2: ecosystem manifest.
        version, manifest, reason = _manifest_version(tree, listing)
        if version:
            return Result(
                product,
                version,
                *STEP_MANIFEST,
                source=f"{prefix}/{manifest}",
                note=_joined(notes, reason),
            )
        notes.append(f"step 2: {reason}")

        # Step 3: changelog.
        version, changelog, reason = _changelog_version(tree, listing)
        if version:
            return Result(
                product,
                version,
                *STEP_CHANGELOG,
                source=f"{prefix}/{changelog}",
                note=_joined(notes, reason),
            )
        notes.append(f"step 3: {reason}")

        # Step 4: UNPINNED.
        return Result(
            product,
            UNPINNED,
            *STEP_UNPINNED,
            source=f"{prefix}/ (no version found)",
            note=_joined(notes, "ESCALATE"),
        )
    except Exception as exc:  # isolation: one bad tree must not lose the other rows
        return Result(
            product,
            UNPINNED,
            *STEP_UNPINNED,
            source=f"{product.vendored_dir}/",
            note=_joined(notes, f"unexpected {type(exc).__name__}") + "; ESCALATE",
        )


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _cell(value: str) -> str:
    """Make a value safe inside a Markdown table cell."""
    return value.replace("|", r"\|").replace("\n", " ").strip() or "-"


def render(results: list[Result], root: str) -> str:
    """Render the committable Markdown report. One row per product, each naming its source."""
    resolved = [r for r in results if r.resolved]
    unpinned = [r for r in results if not r.resolved]

    lines: list[str] = ["# Pinned product versions", ""]

    if unpinned:
        # Loud, at the top, before anything a reader might skim past: an UNPINNED row
        # escalates to the user rather than shipping (design.md, Open Question 5).
        lines += [
            f"> **ESCALATE: {len(unpinned)} of {len(results)} products are `UNPINNED`.** "
            "Do not invent a version and do not start task 18 with one outstanding. "
            "The user supplies the version, or explicitly accepts dropping the product, "
            "before task 4.3 authors the registry entries.",
            ">",
            "> " + ", ".join(f"`{r.product.key}`" for r in unpinned),
            "",
        ]

    lines += [
        f"Captured {datetime.now(timezone.utc).date().isoformat()} (UTC) by "
        "`scripts/capture_pinned_versions.py` (read-only) from the vendored trees "
        "**while every tree was still present on disk**.",
        "",
        "Task 4.3 copies the `Version` column into `growth_api/app/registry.py` verbatim. "
        "`validate_registry` rejects `UNPINNED` by design, so an unresolved row cannot "
        "reach production (R10.6, R10.7).",
        "",
        "Lookup steps, applied per tree in order, stopping at the first hit: "
        "**1 git** (`git -C <tree> rev-parse HEAD`), **2 manifest** (`package.json`, "
        "`pyproject.toml`/`setup.py`, `composer.json`, `go.mod`, `VERSION`, "
        "`project.clj`/`deps.edn`), **3 changelog** (newest version in the tree's "
        "`CHANGELOG`), **4 unpinned** (the literal `UNPINNED`). Step **0 supplied** means "
        "the version came from an upstream release rather than a tree.",
        "",
        "| Key | Product | Vendored dir | Version | Step | Source | Note |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(
            "| `{key}` | {label} | `{vdir}` | `{version}` | {step} {name} | `{source}` | {note} |".format(
                key=_cell(r.product.key),
                label=_cell(r.product.label),
                vdir=_cell(r.product.vendored_dir),
                version=_cell(r.version),
                step=r.step_no,
                name=_cell(r.step_name),
                source=_cell(r.source),
                note=_cell(r.note),
            )
        )

    lines += ["", "## key -> version", "", "```text"]
    width = max((len(r.product.key) for r in results), default=1)
    for r in results:
        lines.append(
            f"{r.product.key.ljust(width)} -> {r.version}"
            f"   (step {r.step_no} {r.step_name}; {r.source})"
        )
    lines += ["```", "", "## Summary", ""]
    lines.append(
        f"{len(results)} products: {len(resolved)} resolved, {len(unpinned)} `UNPINNED`."
    )
    if unpinned:
        lines += ["", "Unresolved, each escalated to the user by task 2.2:", ""]
        for r in unpinned:
            lines.append(
                f"- `{r.product.key}` (`{r.product.vendored_dir}`) - {_cell(r.note)}"
            )
    lines += [
        "",
        f"Repository root read: `{os.path.basename(os.path.abspath(root))}`. "
        "No vendored tree was modified.",
        "",
    ]
    return "\n".join(lines)


def summary_line(results: list[Result]) -> str:
    """The one-line summary, repeated on stderr so it cannot be lost in the report."""
    resolved = [r for r in results if r.resolved]
    unpinned = [r for r in results if not r.resolved]
    head = (
        f"{len(results)} products: {len(resolved)} resolved, {len(unpinned)} UNPINNED."
    )
    if not unpinned:
        return head
    return (
        head
        + " ESCALATE (do not invent a version): "
        + ", ".join(r.product.key for r in unpinned)
    )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _default_root() -> str:
    """The repository root: the parent of this script's `scripts/` directory."""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="capture_pinned_versions.py",
        description=(
            "Read the pinned version of all nineteen Growth OS products from their "
            "vendored trees. Read-only: no tree is written to, moved, deleted or "
            "git-mutated."
        ),
    )
    parser.add_argument(
        "output",
        nargs="?",
        help="optional path to write the Markdown report to (task 2.2 commits it to docs/pinned-versions.md)",
    )
    parser.add_argument(
        "--root",
        default=_default_root(),
        help="repository root holding the vendored trees (default: the parent of scripts/)",
    )
    parser.add_argument(
        "--chatwoot-version",
        default=None,
        help=(
            "Chatwoot's version from its upstream release; Chatwoot has no vendored tree, "
            "so without this it stays UNPINNED and escalated"
        ),
    )
    args = parser.parse_args(argv)

    problems = product_table_problems()
    if problems:
        for problem in problems:
            print(f"product table: {problem}", file=sys.stderr)
        return 2

    root = os.path.abspath(args.root)
    results = [resolve(p, root, args.chatwoot_version) for p in PRODUCTS]
    report = render(results, root)

    sys.stdout.write(report)
    if not report.endswith("\n"):
        sys.stdout.write("\n")

    if args.output:
        out_path = os.path.abspath(args.output)
        try:
            parent = os.path.dirname(out_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(out_path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(report)
        except OSError as exc:
            print(f"could not write {args.output}: {type(exc).__name__}", file=sys.stderr)
            return 1
        print(f"written: {args.output}", file=sys.stderr)

    print(summary_line(results), file=sys.stderr)
    # Exit 0 even with UNPINNED rows: that is a legitimate outcome for task 2.2 to
    # escalate, not a failure of this capture.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
