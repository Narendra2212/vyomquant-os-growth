"""Repository hygiene, deployment boundary and documentation checks (tasks 18.4, 19.5).

Example-based by design: these assert facts about the repository, which do not vary with
generated input. Requirements 10.1-10.5, 11.1, 11.3, 11.4, 8.6, 8.7, 13.4.
"""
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

    def test_no_migration_numbered_005_or_higher(self):
        """This feature adds no schema change; 001-004 are the whole set."""
        files = sorted(p.name for p in (ROOT / "growth_api" / "app" / "sql").glob("*.sql"))
        assert files == [
            "001_schema.sql",
            "002_affiliates_referrals_launch.sql",
            "003_content_studio.sql",
            "004_users_sessions_audit.sql",
        ], files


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
