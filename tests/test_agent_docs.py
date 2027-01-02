"""The generated catalogues match the code, and the hand-written documents name real things."""
import re
import subprocess
import sys
from pathlib import Path

from growth_api.app.agents import config

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "ai-company-os"
NAMES = {"REPOSITORY_DISCOVERY", "ARCHITECTURE", "AGENT_CATALOG", "TASK_AGENT_LIFECYCLE", "TOOL_CATALOG",
         "SAAS_INTEGRATION", "SECURITY_AND_APPROVALS", "PROVIDER_CONFIGURATION", "WORKFLOWS",
         "OPERATIONS_RUNBOOK", "ROLLOUT_AND_ROLLBACK", "IMPLEMENTATION_CHECKLIST"}


def test_every_document_exists_and_the_generated_ones_are_current():
    assert NAMES == {p.stem for p in DOCS.glob("*.md")}
    found = subprocess.run([sys.executable, "scripts/sync_agent_docs.py", "--check"], cwd=ROOT,
                           capture_output=True, text=True, timeout=120)
    assert found.returncode == 0, found.stdout + found.stderr


def test_links_files_and_settings_named_in_the_documents_exist():
    env = (ROOT / ".env.example").read_text("utf-8")
    known = {*config.FLAGS, *config.INTS, *config.MONEY, *config.MODELS, *config.DATA_CLASSES}
    for path in DOCS.glob("*.md"):
        text = path.read_text("utf-8")
        for link in re.findall(r"\]\((?!http)([^)#]+)", text):
            assert (path.parent / link).exists(), (path.name, link)
        for name in re.findall(r"`(AGENT_[A-Z_]+[A-Z])(?:=[^`]*)?`", text):
            assert name in known or re.search(rf"^{name}=", env, re.M), (path.name, name)
        for script in re.findall(r"scripts/\w+\.(?:py|sh)", text):
            assert (ROOT / script).exists(), (path.name, script)
