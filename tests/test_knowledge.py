"""What the content AI is told: the knowledge files, the entries added in the app, which sections
a prompt receives, and that every content call actually carries them. No model is called."""
import os
import secrets
import types

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, knowledge, llm, main  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate
    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated):
    q("TRUNCATE ai_knowledge_entries, sessions, org_memberships, users RESTART IDENTITY CASCADE")
    knowledge.invalidate()
    auth.CURRENT_USER.set(None)
    yield
    knowledge.invalidate()
    auth.CURRENT_USER.set(None)


def client_as(role):
    u = one("""INSERT INTO users (email, name, role, org_id, password_hash)
               VALUES (%s,'t',%s,1,'x') RETURNING id""", (f"{role}@x.in", role))
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    c = TestClient(main.app)
    c.cookies.set(auth.SESSION_COOKIE, token)
    return c


# ------------------------------------------------------------------------------ parsing

def test_parse_reads_metadata_and_body():
    secs = knowledge.parse("# T\n\n## One\ntags: alpha, beta gamma\nchannels: x, reddit\n"
                           "always: true\nBody line.\n\n## Two\nOther body.\n", "f.md")
    assert [s.title for s in secs] == ["One", "Two"]
    one_ = secs[0]
    assert one_.always and one_.channels == {"x", "reddit"}
    assert {"alpha", "beta gamma", "beta", "gamma"} <= one_.tags
    assert one_.body == "Body line."
    assert not secs[1].always and secs[1].body == "Other body."


def test_every_shipped_file_parses_into_sections():
    secs = knowledge.file_sections()
    sources = {s.source for s in secs}
    assert {"product.md", "claims.md", "regulation.md", "platforms.md", "trading.md",
            "growth.md"} <= sources
    assert "README.md" not in sources
    assert all(s.title and s.body for s in secs)
    assert any(s.always for s in secs)


# ------------------------------------------------------------------------------ selection

def titles(query, channel=""):
    return [s.title for s in knowledge.select(query, channel)]


def test_always_sections_are_always_included():
    always = [s.title for s in knowledge.file_sections() if s.always]
    picked = titles("completely unrelated words")
    assert always and all(t in picked for t in always)


def test_channel_rules_are_included_for_the_channel_only():
    assert any("TikTok" in t for t in titles("risk sizing", "tiktok"))
    assert not any("TikTok" in t for t in titles("risk sizing", "linkedin"))
    # The app's channel names map onto the knowledge's names.
    assert any(t.startswith("X ") for t in titles("risk", "twitter"))


@pytest.mark.parametrize("query,expected", [
    ("crypto tax TDS 30% for futures traders in India", "India: crypto tax (VDA)"),
    ("why your backtest is overfitted", "Backtesting pitfalls"),
    ("walk-forward and monte carlo validation", "Walk-forward and Monte Carlo"),
    ("FIU-IND registered exchanges", "India: FIU-IND registration and offshore exchanges"),
    ("FCA rules for UK crypto promotion", "United Kingdom: FCA crypto financial promotions"),
    ("how to grow a creator marketplace flywheel", "Creator and marketplace flywheel"),
])
def test_relevant_section_is_selected(query, expected):
    assert expected in titles(query)


def test_budget_is_respected():
    secs = knowledge.select("india crypto tax backtest risk creators seo forex", "instagram",
                            budget=3000)
    total = sum(len(s.text()) + 2 for s in secs)
    assert total <= 3000 or len(secs) == 1


def test_context_wraps_sections_and_is_empty_safe(monkeypatch):
    block = knowledge.context("backtest overfitting", "x")
    assert block.startswith("REFERENCE KNOWLEDGE")
    assert "### Backtesting pitfalls" in block
    monkeypatch.setattr(knowledge, "select", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    assert knowledge.context("anything") == ""


def test_db_entries_are_used_and_can_be_disabled():
    q("""INSERT INTO ai_knowledge_entries (title, body, tags, channels, always)
         VALUES ('Rebalancing block', 'A new portfolio rebalancing node.', 'rebalancing', '', false)""")
    knowledge.invalidate()
    assert "Rebalancing block" in titles("portfolio rebalancing")
    q("UPDATE ai_knowledge_entries SET enabled = false")
    knowledge.invalidate()
    assert "Rebalancing block" not in titles("portfolio rebalancing")


# ------------------------------------------------------------------------------ the prompts

class FakeResponses:
    def __init__(self):
        self.calls = []

    def create(self, **kw):
        self.calls.append(kw)
        return types.SimpleNamespace(output_text='{"title": "t", "body": "b"}', usage=None,
                                     output=[])


@pytest.fixture
def fake_model(monkeypatch):
    fake = FakeResponses()
    monkeypatch.setattr(llm, "client", lambda: types.SimpleNamespace(responses=fake))
    monkeypatch.setattr(llm, "_log_usage", lambda *a, **k: None)
    return fake


def test_brand_brief_lists_the_plans():
    assert "Rs 499" in llm.BRAND_BRIEF and "Pro Quant" in llm.BRAND_BRIEF
    assert "Plans and prices" in llm.BRAND_BRIEF


def test_draft_content_carries_brief_then_knowledge(fake_model):
    llm.draft_content("Indian crypto tax for futures traders", "tiktok", "india_tax")
    instructions = fake_model.calls[0]["instructions"]
    assert instructions.startswith(llm.BRAND_BRIEF)  # the cached prefix stays first
    assert "India: crypto tax (VDA)" in instructions
    assert "### TikTok" in instructions


def test_calls_without_knowledge_are_unchanged(fake_model):
    llm.complete("hello")
    assert fake_model.calls[0]["instructions"] == llm.BRAND_BRIEF


def test_comparison_and_launch_carry_knowledge(fake_model):
    llm.comparison_page("Tradetron")
    llm.launch_kit(["3Commas"])
    for call in fake_model.calls:
        assert "REFERENCE KNOWLEDGE" in call["instructions"]


# ------------------------------------------------------------------------------ the page

def test_page_preview_and_admin_editing():
    viewer = client_as("viewer")
    r = viewer.get("/admin/knowledge", params={"test": "crypto tax", "channel": "instagram"})
    assert r.status_code == 200
    assert "India: crypto tax (VDA)" in r.text and "Add knowledge" not in r.text
    assert viewer.post("/admin/knowledge/new", data={"title": "a", "body": "b"},
                       follow_redirects=False).status_code in (303, 403)
    assert one("SELECT count(*) AS n FROM ai_knowledge_entries")["n"] == 0

    admin = client_as("admin")
    r = admin.post("/admin/knowledge/new", data={"title": "New rule", "body": "Body text",
                                                 "tags": "rule", "always": "1"},
                   follow_redirects=False)
    assert r.status_code == 303
    row = one("SELECT * FROM ai_knowledge_entries")
    assert row["always"] and row["enabled"]
    assert "New rule" in titles("anything")
    admin.post(f"/admin/knowledge/{row['id']}/toggle", follow_redirects=False)
    assert not one("SELECT enabled FROM ai_knowledge_entries")["enabled"]
    admin.post(f"/admin/knowledge/{row['id']}/delete", follow_redirects=False)
    assert one("SELECT count(*) AS n FROM ai_knowledge_entries")["n"] == 0
