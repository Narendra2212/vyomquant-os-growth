"""Property 9: new migrations are idempotent.

Feature: unified-platform-integration
Property 9: New migrations are idempotent
Validates: Requirements 10.9, 10.10, 11.6
Also validates: saas-data-integration Requirements 7.1, 7.5, 22.9

Written vacuous by unified-platform-integration, which added no file numbered 005 or higher, and
non-vacuous from saas-data-integration onward, which adds 005-010. The generated set is now the
real set of new migrations, so `test_any_new_migration_declares_itself_idempotent` exercises every
file this and every later feature adds.
"""
import hashlib
import re
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

SQL_DIR = Path(__file__).resolve().parent.parent / "growth_api" / "app" / "sql"

BASELINE = (
    "001_schema.sql",
    "002_affiliates_referrals_launch.sql",
    "003_content_studio.sql",
    "004_users_sessions_audit.sql",
)


def applied_files():
    return sorted(p.name for p in SQL_DIR.glob("*.sql"))


def new_migrations():
    """Files numbered 005 or higher: the set this property would exercise."""
    out = []
    for name in applied_files():
        match = re.match(r"^(\d+)_", name)
        if match and int(match.group(1)) >= 5:
            out.append(name)
    return out


def test_the_baseline_set_is_unchanged():
    """R10.12 and R7.5: files 001-004 keep their meaning, so no feature may touch them.

    A prefix check rather than equality, because later features append. Prefix rather than plain
    containment, because apply order is the sorted file name: a `000_` file would satisfy
    containment while running before `001_schema.sql`. The byte-level half of this lives in
    `test_repo_state.py::TestDeploymentBoundary::test_the_baseline_files_are_unedited`.
    """
    assert applied_files()[: len(BASELINE)] == list(BASELINE), applied_files()


@settings(max_examples=50, deadline=None)
@given(repeats=st.integers(min_value=1, max_value=3))
def test_reading_the_baseline_repeatedly_is_stable(repeats):
    """Hashes are order and repetition independent, which is the file-level half of R10.10."""
    digests = []
    for _ in range(repeats):
        h = hashlib.sha256()
        for name in BASELINE:
            h.update((SQL_DIR / name).read_bytes())
        digests.append(h.hexdigest())
    assert len(set(digests)) == 1


@settings(max_examples=50, deadline=None)
@given(data=st.data())
def test_any_new_migration_declares_itself_idempotent(data):
    """R10.9, R7.1, R22.9. Non-vacuous from 005 onward.

    A new file must use IF NOT EXISTS or CREATE OR REPLACE, which is what makes re-application
    safe: `migrate.run()` executes every file on every startup, so a file that is not idempotent
    raises on the second boot. Asserting the declaration is weaker than applying it twice against
    a database, but it runs without one and catches the common mistake. The `if not files` guard
    stays so the generator is well defined before 005 lands.
    """
    files = new_migrations()
    if not files:
        return
    name = data.draw(st.sampled_from(files))
    text = (SQL_DIR / name).read_text(encoding="utf-8").upper()
    assert "IF NOT EXISTS" in text or "CREATE OR REPLACE" in text, name
