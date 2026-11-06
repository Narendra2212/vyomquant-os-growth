"""Repository hygiene, deployment boundary and documentation checks (tasks 18.4, 19.5).

Example-based by design: these assert facts about the repository, which do not vary with
generated input. Requirements 10.1-10.5, 11.1, 11.3, 11.4, 8.6, 8.7, 13.4.
"""
import hashlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

#: The seventeen vendored trees. n8n is deliberately absent: that directory holds first-party
#: generated workflows, not vendored n8n source, so ignoring it would drop real content.
VENDORED = (
    "activepieces-main", "analytics-master", "glitchtip-master", "listmonk-master",
    "mautic-7.x", "metabase-master", "novu-next", "openenrich-main",
    "opentelemetry-collector-main", "posthog-master", "postiz-app-main", "postmill-app-main",
    "sentry-master", "temporal-main", "twenty-main", "uptime-kuma-master", "windmill-main",
)

COMPOSE_SERVICES = {"postgres", "growth-api", "n8n", "caddy", "backup"}

SQL_DIR = ROOT / "growth_api" / "app" / "sql"

#: A migration file name: three digits, an underscore, a name. `migrate.run()` applies
#: `sorted(SQL_DIR.glob("*.sql"))`, so an unnumbered file sorts ahead of `001_schema.sql` and
#: runs before the tables it would touch exist.
NUMBERED = re.compile(r"^\d{3}_.+\.sql$")

#: What makes re-application safe, and so what every file must declare. `migrate.run()` executes
#: every file on every startup, not just the new ones, so a file without one of these fails the
#: second boot.
IDEMPOTENT_MARKERS = ("IF NOT EXISTS", "CREATE OR REPLACE")

#: SHA-256 of each pre-feature file. Pinned rather than merely listed by name: later features are
#: additive, and editing an applied file's meaning is the mistake this catches. Digests are taken
#: over LF-normalised bytes so a CRLF checkout reports edits, not line endings.
BASELINE_DIGESTS = {
    "001_schema.sql":
        "cedfd92fb182f945f14f1474db8eab07dfb54a70ad3f080d7e2ba887efce472b",
    "002_affiliates_referrals_launch.sql":
        "ba7ad58534000fae765fb883a54d9c39757deaabe196687549e8397ca133a177",
    "003_content_studio.sql":
        "52a09737feeb0d53b8c8edaedcb8f2c6057943b9e726844bdcd976cf2f0e1aa9",
    "004_users_sessions_audit.sql":
        "38f11dc9df339b85c49b86063afa8c3b05305b2ac6fa5b93bbcca436491f0ff7",
}


def migration_names():
    return sorted(p.name for p in SQL_DIR.glob("*.sql"))


def lf_digest(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def gitignore_lines():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]


class TestGitignore:
    def test_every_pattern_appears_exactly_once(self):
        """R10.3. The pre-feature file listed backups/ twice."""
        lines = gitignore_lines()
        duplicates = sorted({p for p in lines if lines.count(p) > 1})
        assert duplicates == [], duplicates

    @pytest.mark.parametrize("pattern", [p + "/" for p in VENDORED])
    def test_each_vendored_tree_is_ignored(self, pattern):
        """R10.1."""
        assert pattern in gitignore_lines(), pattern

    @pytest.mark.parametrize("pattern", [
        ".env", ".venv/", "node_modules/", "__pycache__/", ".pytest_cache/", "backups/", "*.bak",
    ])
    def test_local_state_is_ignored(self, pattern):
        """R10.2."""
        assert pattern in gitignore_lines(), pattern

    def test_the_n8n_directory_is_not_ignored(self):
        """Guards a real mistake: n8n/ holds generated first-party workflows."""
        lines = gitignore_lines()
        assert "n8n/" not in lines and "n8n" not in lines
        assert (ROOT / "n8n" / "workflows").is_dir()


class TestDeploymentBoundary:
    def test_compose_declares_exactly_five_services(self):
        """R11.1. Products are configured and connected, never installed by this repo."""
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        body = text.split("services:", 1)[1]
        # Stop at the next top-level key. Without this the volumes block (pgdata, n8ndata,
        # caddydata) is indented the same two spaces and reads as a service.
        cut = re.search(r"^[a-z]", body, flags=re.MULTILINE)
        if cut:
            body = body[: cut.start()]
        names = set(re.findall(r"^  ([a-z][a-z0-9_-]*):", body, flags=re.MULTILINE))
        assert names == COMPOSE_SERVICES, sorted(names)

    def test_every_migration_is_numbered(self):
        """R7.1, R22.9. Apply order is the sorted file name, so the number is the order."""
        names = migration_names()
        assert names, "no migrations found in " + str(SQL_DIR)
        unnumbered = [n for n in names if not NUMBERED.match(n)]
        assert unnumbered == [], unnumbered

    def test_every_migration_declares_itself_idempotent(self):
        """R7.1, R22.9. Every file is re-applied on every startup, so this is not advisory."""
        offenders = []
        for name in migration_names():
            text = (SQL_DIR / name).read_text(encoding="utf-8").upper()
            if not any(marker in text for marker in IDEMPOTENT_MARKERS):
                offenders.append(name)
        assert offenders == [], offenders

    def test_the_baseline_files_are_unedited(self):
        """R7.5. Later features add files; they never change what an applied file means."""
        missing = [n for n in BASELINE_DIGESTS if not (SQL_DIR / n).is_file()]
        assert missing == [], missing
        edited = [n for n, want in BASELINE_DIGESTS.items() if lf_digest(SQL_DIR / n) != want]
        assert edited == [], edited


class TestGeneratedDocsAreInSync:
    """R8.6, R8.7, R10.7: both files are derived from the registry, so drift is a failure."""

    @pytest.mark.parametrize("script", ["sync_env_example.py", "sync_readme_products.py"])
    def test_generator_reports_in_sync(self, script):
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / script), "--check"],
            capture_output=True, text=True, timeout=120, cwd=str(ROOT),
        )
        assert result.returncode == 0, result.stdout + result.stderr


class TestEnvExample:
    def test_every_declared_variable_has_a_placeholder(self):
        """R8.6."""
        from growth_api.app import registry

        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        missing = [n for n in sorted(registry.declared_env_names()) if n + "=" not in text]
        assert missing == [], missing

    def test_every_credential_placeholder_is_empty(self):
        """R8.7. A committed credential is the failure this guards."""
        from growth_api.app import registry

        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        for name in sorted(registry.secret_env_names()):
            for line in text.splitlines():
                if line.startswith(name + "="):
                    value = line.split("=", 1)[1].split("#")[0].strip()
                    assert value == "", (name, value)


class TestReadme:
    @pytest.mark.parametrize("needle", [
        "## Integrated products",
        "### Re-obtaining a vendored tree",
        "### Heavy products",
        "### Onboarding the next product",
        "configures and connects",
        "SecureString",
    ])
    def test_readme_documents_the_boundary(self, needle):
        """R10.7, R10.8, R11.3, R11.4, R13.4."""
        assert needle in (ROOT / "README.md").read_text(encoding="utf-8")

    def test_every_product_appears_in_the_table(self):
        from growth_api.app import registry

        text = (ROOT / "README.md").read_text(encoding="utf-8")
        for entry in registry.REGISTRY:
            assert "`" + entry.version + "`" in text, entry.key


class TestPendingDeletions:
    """R10.4 and R10.5 cannot pass until the user approves the deletions in task 18.

    Marked xfail rather than skipped so the gap stays visible in every run, and so the day the
    files are removed these report xpass and the markers can come off.
    """

    def test_no_bak_files_remain(self):
        found = [str(p.relative_to(ROOT)) for p in ROOT.rglob("*.bak")
                 if not any(part in VENDORED or part == ".venv" for part in p.parts)]
        assert found == [], found

    @pytest.mark.xfail(
        reason=(
            "Blocked, not merely unconfirmed: vq-growth/ is not a duplicate. It holds five "
            "products absent from the parent, including chatwoot-develop, which the registry "
            "records as having no local tree. Deleting it would lose ~654 MB of source."
        ),
        strict=False,
    )
    def test_no_nested_duplicate_tree(self):
        assert not (ROOT / "vq-growth").exists()
