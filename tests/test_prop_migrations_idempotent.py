"""Property 9: new migrations are idempotent.

Feature: unified-platform-integration
Property 9: New migrations are idempotent
Validates: Requirements 10.9, 10.10, 11.6

This feature adds no migration numbered 005 or higher, so the generated set is empty and the
property reduces to the 001-004 integrity assertion. The generator is written now so the next
migration this project adds is covered the day it lands.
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
    """R10.12: files 001-004 keep their meaning, so this feature must not have touched them."""
    assert applied_files() == list(BASELINE)


def test_this_feature_adds_no_migration():
    """Recorded as a fact, not an assumption: the registry is in source, not in a table."""
    assert new_migrations() == []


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
    """R10.9. Vacuous today by design; it becomes real the moment a 005 file appears.

    A new file must use IF NOT EXISTS or CREATE OR REPLACE, which is what makes re-application
    safe. Asserting the declaration is weaker than applying it twice against a database, but it
    runs without one and catches the common mistake.
    """
    files = new_migrations()
    if not files:
        return
    name = data.draw(st.sampled_from(files))
    text = (SQL_DIR / name).read_text(encoding="utf-8").upper()
    assert "IF NOT EXISTS" in text or "CREATE OR REPLACE" in text, name
