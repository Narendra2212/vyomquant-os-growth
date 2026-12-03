"""Stage HEAD's version of a shared file plus exactly one of this author's hunks.

WHY THIS EXISTS.

Two agents are editing this working tree at once. `video.py` and `veostudio.py` each carry a
large in-flight change from the other session alongside a single one-line provenance stamp from
this one. `git add` on either file would commit the other session's work half-finished, which has
already happened once in this repository and produced a real defect: a commit captured a
partially-edited function and broke `video.capabilities()`.

So instead of staging the working file, this reconstructs the file as HEAD has it, applies only
the named replacement, and writes that blob into the index directly. The working tree is never
touched, so the other session does not notice and loses nothing.

Verification is separate and necessary: what the tests just exercised is the working tree, not
this blob. `git worktree add` on the resulting commit, then run the affected suites there.

Usage:
    python scripts/stage_my_hunk.py <path> <marker-file>

where <marker-file> contains the old text and the new text separated by a line of exactly
"=====SPLIT=====". Both must match HEAD's content exactly once.
"""

import subprocess
import sys
import tempfile
from pathlib import Path

SPLIT = "=====SPLIT====="


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    path, marker_path = sys.argv[1], sys.argv[2]

    marker = Path(marker_path).read_text(encoding="utf-8")
    if SPLIT not in marker:
        print(f"marker file has no {SPLIT} line")
        return 2
    old, new = marker.split(SPLIT, 1)
    old, new = old.strip("\n"), new.strip("\n")

    head = subprocess.run(["git", "show", f"HEAD:{path}"], capture_output=True, check=True).stdout
    text = head.decode("utf-8")

    count = text.count(old)
    if count != 1:
        print(f"refusing: the old text appears {count} times in HEAD:{path}, expected exactly 1")
        return 1
    rebuilt = text.replace(old, new)

    with tempfile.NamedTemporaryFile("wb", suffix=".py", delete=False) as fh:
        fh.write(rebuilt.encode("utf-8"))
        temp = fh.name

    sha = subprocess.run(["git", "hash-object", "-w", temp],
                         capture_output=True, check=True).stdout.decode().strip()
    subprocess.run(["git", "update-index", "--cacheinfo", f"100644,{sha},{path}"], check=True)
    print(f"staged {path} as {sha[:12]} (HEAD + 1 hunk, working tree untouched)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
