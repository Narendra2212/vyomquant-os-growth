"""The composer: one brief, one item, one target per destination.

The composer is the piece most able to do damage quietly, because it is the only screen that
creates publishable rows in bulk. Five properties are asserted hardest:

**It creates one item, not one per destination.** A campaign to five places is one body, one
compliance result and one approval trail, which is what `social_approvals` exists to record.

**It never writes targets itself.** `publishing.create_item` does, because that module is the
only writer of targets and approvals. The composer supplies content.

**It cannot reach another organisation's destination**, even though the ids come from a form.

**It composes, it does not approve or schedule.** An editor may compose; approving and scheduling
stay at `manager` inside `publishing`. Nothing arrives approved.

**A cross-post is a starting point, not a publication.** Without AI drafting every destination
starts from the master brief, and that is fine precisely because nothing publishes until a
reviewer has read each version.
"""
import json
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, llm, main, publishing, social, socialui  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="

CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")
DIRTY = "Guaranteed 20% returns every month, risk-free."


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_post_metrics, social_account_health, social_platform_post_data,
          social_approvals, social_platform_targets, social_destinations, social_content_items,
          social_accounts, media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("DISCORD_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tg")
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user(email="ed@vyomquant.in", role="editor", org_id=1):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
              (email, email.split("@")[0], role, org_id))
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def editor():
    return user()


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def account(platform="telegram", external_id="bot", identity="", org_id=1):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, identity_key)
                  VALUES (%s,%s,%s,'VQ',%s) RETURNING *""",
               (org_id, platform, external_id, identity))


def destination(acct, external="@vq", name="Brand channel", *, ready=True, org_id=1):
    dest = social.create_destination(
        org_id=org_id, account_id=acct["id"], platform=acct["platform"],
        external_destination_id=external, destination_name=name, connection_mode="bot")
    if ready:
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
        social.confirm_posting(dest["id"], org_id, auth.CURRENT_USER.get())
    return social.destination(dest["id"], org_id)


def compose(client, **data):
    payload = {"title": "Signal Trace launch", "body": CLEAN}
    payload.update(data)
    return client.post("/admin/social/compose/create", data=payload, follow_redirects=False)


# =============================================================================================
# the form
# =============================================================================================

class TestComposePage:
    def test_it_asks_for_destinations_first_when_there_are_none(self, editor):
        page = client_for(editor).get("/admin/social/compose").text
        assert "No destination is configured" in page
        assert "/admin/social/destinations" in page

    def test_it_lists_destinations_grouped_by_platform(self, editor):
        destination(account(), name="Brand channel")
        destination(account(platform="discord", external_id="d"), external="555",
                    name="#announcements")
        page = client_for(editor).get("/admin/social/compose").text
        assert "Telegram" in page and "Discord" in page
        assert "Brand channel" in page and "#announcements" in page

    def test_a_blocked_destination_is_shown_unchecked_with_its_reason(self, editor):
        destination(account(), ready=False)
        page = client_for(editor).get("/admin/social/compose").text
        assert "unverified" in page

    def test_a_ready_destination_is_preselected(self, editor):
        destination(account())
        page = client_for(editor).get("/admin/social/compose").text
        assert "checked" in page
        assert "ready" in page

    def test_ai_drafting_is_disabled_without_a_key(self, editor):
        destination(account())
        page = client_for(editor).get("/admin/social/compose").text
        assert "AI drafting is unavailable" in page
        assert "disabled" in page

    def test_ai_drafting_is_offered_with_a_key(self, editor, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "k")
        destination(account())
        page = client_for(editor).get("/admin/social/compose").text
        assert "AI drafting is unavailable" not in page

    def test_it_says_the_tracked_link_is_not_inserted(self, editor):
        destination(account())
        page = client_for(editor).get("/admin/social/compose").text
        assert "not</b> inserted" in page or "not inserted" in page

    def test_it_points_at_the_one_approval_queue(self, editor):
        destination(account())
        page = client_for(editor).get("/admin/social/compose").text
        assert "/admin/publishing" in page
        assert "one gate, not two" in page


# =============================================================================================
# creation
# =============================================================================================

class TestCreation:
    def test_one_item_with_one_target_per_destination(self, editor):
        acct = account()
        first = destination(acct, external="@vq", name="Brand")
        second = destination(acct, external="@vq_tech", name="Tech")
        response = compose(client_for(editor),
                           destination=[str(first["id"]), str(second["id"])])
        assert response.status_code == 303

        items = q("SELECT * FROM social_content_items")
        assert len(items) == 1
        targets = q("SELECT * FROM social_platform_targets ORDER BY id")
        assert len(targets) == 2
        assert {t["destination_id"] for t in targets} == {first["id"], second["id"]}
        assert all(t["item_id"] == items[0]["id"] for t in targets)

    def test_two_platforms_in_one_campaign(self, editor):
        tg = destination(account(), name="Brand")
        dc = destination(account(platform="discord", external_id="d"), external="555",
                         name="#news")
        compose(client_for(editor), destination=[str(tg["id"]), str(dc["id"])])
        assert {t["platform"] for t in q("SELECT platform FROM social_platform_targets")} == \
            {"telegram", "discord"}

    def test_it_redirects_to_the_existing_approval_queue(self, editor):
        dest = destination(account())
        response = compose(client_for(editor), destination=[str(dest["id"])])
        item = one("SELECT id FROM social_content_items")
        assert response.headers["location"].startswith(f"/admin/publishing/{item['id']}")

    def test_nothing_arrives_approved(self, editor):
        """The composer composes. Approval is a separate act by a manager."""
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])])
        item = one("SELECT status FROM social_content_items")
        assert item["status"] == "preparing"
        assert {t["status"] for t in q("SELECT status FROM social_platform_targets")} \
            <= {"processing", "draft"}

    def test_the_approval_trail_records_the_destinations(self, editor):
        acct = account()
        first = destination(acct, external="@vq", name="Brand")
        second = destination(acct, external="@vq_tech", name="Tech")
        compose(client_for(editor), destination=[str(first["id"]), str(second["id"])])
        row = one("SELECT * FROM social_approvals ORDER BY id LIMIT 1")
        assert row["decision"] == "submitted"
        assert "Brand" in row["note"] and "Tech" in row["note"]

    def test_each_target_starts_from_the_master_brief(self, editor):
        """A starting point, not a cross-post: nothing publishes before a reviewer reads it."""
        acct = account()
        first = destination(acct, external="@vq", name="Brand")
        second = destination(acct, external="@vq_tech", name="Tech")
        compose(client_for(editor), destination=[str(first["id"]), str(second["id"])])
        bodies = [t["body"] for t in q("SELECT body FROM social_platform_targets")]
        assert all(CLEAN.startswith(b[:60]) for b in bodies)

    def test_the_body_is_trimmed_to_each_platforms_limit(self, editor):
        from growth_api.app import media
        dest = destination(account())
        long_body = "x" * 3000
        compose(client_for(editor), destination=[str(dest["id"])], body=long_body)
        body = one("SELECT body FROM social_platform_targets")["body"]
        assert len(body) <= (media.PLATFORM_SPECS["telegram"].text_limit or 10 ** 6)

    def test_the_audit_log_records_the_composition(self, editor):
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])])
        assert one("SELECT 1 FROM audit_log WHERE action = 'social_composed'") is not None


class TestRefusals:
    def test_a_missing_title_is_refused(self, editor):
        dest = destination(account())
        response = compose(client_for(editor), destination=[str(dest["id"])], title="")
        assert "title" in response.headers["location"]
        assert q("SELECT id FROM social_content_items") == []

    def test_a_missing_brief_is_refused(self, editor):
        dest = destination(account())
        response = compose(client_for(editor), destination=[str(dest["id"])], body="")
        assert q("SELECT id FROM social_content_items") == []

    def test_no_destination_is_refused(self, editor):
        destination(account())
        response = compose(client_for(editor), destination=[])
        assert "at+least+one" in response.headers["location"]
        assert q("SELECT id FROM social_content_items") == []

    def test_a_non_numeric_destination_is_ignored_not_crashed(self, editor):
        destination(account())
        response = compose(client_for(editor), destination=["abc"])
        assert response.status_code == 303
        assert q("SELECT id FROM social_content_items") == []

    def test_another_organisations_destination_is_refused(self, editor):
        """The ids come from a form, so every one is re-read under the caller's organisation."""
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        foreign_acct = account(external_id="their-bot", org_id=other["id"])
        foreign = social.create_destination(
            org_id=other["id"], account_id=foreign_acct["id"], platform="telegram",
            external_destination_id="@theirs", connection_mode="bot")
        response = compose(client_for(editor), destination=[str(foreign["id"])])
        assert "does+not+belong" in response.headers["location"]
        assert q("SELECT id FROM social_content_items") == []

    def test_a_viewer_cannot_compose(self, editor):
        dest = destination(account())
        viewer = user("vw@vyomquant.in", "viewer")
        assert compose(client_for(viewer),
                       destination=[str(dest["id"])]).status_code == 403
        assert q("SELECT id FROM social_content_items") == []

    def test_the_compliance_gate_runs_at_creation(self, editor):
        """A blocking claim is visible before anyone edits per-destination copy."""
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])], body=DIRTY)
        item = one("SELECT compliance FROM social_content_items")
        assert item["compliance"]["ok"] is False

    def test_a_blocked_item_cannot_be_approved(self, editor):
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])], body=DIRTY)
        item = one("SELECT id FROM social_content_items")
        manager = user("mgr@vyomquant.in", "manager")
        with pytest.raises(Exception):
            publishing.approve(item["id"], manager)


class TestTrackedLinks:
    def test_a_link_is_recorded_per_destination(self, editor):
        acct = account(identity="vyomquant_algo")
        first = destination(acct, external="@vq", name="Brand")
        second = destination(acct, external="@vq_tech", name="Tech")
        compose(client_for(editor), destination=[str(first["id"]), str(second["id"])],
                link="https://vyomquant.in/start")
        urls = [t["tracked_url"] for t in
                q("SELECT tracked_url FROM social_platform_targets ORDER BY id")]
        assert all(u.startswith("https://vyomquant.in/start?") for u in urls)
        assert "utm_content=brand" in urls[0]
        assert "utm_content=tech" in urls[1]

    def test_the_platform_is_the_source(self, editor):
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])],
                link="https://vyomquant.in/start")
        assert "utm_source=telegram" in one(
            "SELECT tracked_url FROM social_platform_targets")["tracked_url"]

    def test_no_link_means_no_tracked_url(self, editor):
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])])
        assert one("SELECT tracked_url FROM social_platform_targets")["tracked_url"] == ""

    def test_the_link_is_not_inserted_into_the_body(self, editor):
        """Rewriting the body after the compliance gate would publish unreviewed text."""
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])],
                link="https://vyomquant.in/start")
        assert "utm_source" not in one("SELECT body FROM social_platform_targets")["body"]


class TestScheduling:
    def test_an_intended_time_lands_on_the_item_not_the_targets(self, editor):
        """An editor records intent; a manager schedules the destinations."""
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])],
                scheduled_at="2027-03-01T10:30")
        assert one("SELECT scheduled_at FROM social_content_items")["scheduled_at"] is not None
        assert one("SELECT scheduled_at FROM social_platform_targets")["scheduled_at"] is None

    def test_no_time_leaves_both_unset(self, editor):
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])])
        assert one("SELECT scheduled_at FROM social_content_items")["scheduled_at"] is None


class TestAiDrafting:
    def test_each_destination_gets_its_own_draft(self, editor, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "k")
        seen = []

        def fake(topic, channel, angle=None, instruction=None):
            seen.append((channel, instruction))
            return {"title": f"{channel} title", "body": f"native copy for {channel}"}

        monkeypatch.setattr(llm, "draft_content", fake)
        tg = destination(account(), name="Brand")
        dc = destination(account(platform="discord", external_id="d"), external="555",
                         name="#news")
        compose(client_for(editor), destination=[str(tg["id"]), str(dc["id"])], generate="1")

        bodies = {t["platform"]: t["body"] for t in
                  q("SELECT platform, body FROM social_platform_targets")}
        assert bodies["telegram"] == "native copy for telegram"
        assert bodies["discord"] == "native copy for discord"
        assert {c for c, _ in seen} == {"telegram", "discord"}

    def test_the_destination_name_and_guidelines_reach_the_prompt(self, editor, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "k")
        captured = {}

        def fake(topic, channel, angle=None, instruction=None):
            captured["instruction"] = instruction
            return {"title": "t", "body": "b"}

        monkeypatch.setattr(llm, "draft_content", fake)
        dest = destination(account(), name="Founders group")
        social.set_community_rules(dest["id"], 1, promotional_allowed=True,
                                   requires_moderator_approval=False, min_hours_between_posts=0,
                                   rules_url="", guidelines="No referral links.",
                                   allowed_content_types=[])
        compose(client_for(editor), destination=[str(dest["id"])], generate="1")
        assert "Founders group" in captured["instruction"]
        assert "No referral links." in captured["instruction"]

    def test_a_failed_draft_falls_back_to_the_brief_and_says_so(self, editor, monkeypatch):
        """Losing one platform's phrasing beats losing the campaign, but it is reported."""
        monkeypatch.setenv("XAI_API_KEY", "k")
        monkeypatch.setattr(llm, "draft_content",
                            lambda **kw: (_ for _ in ()).throw(RuntimeError("upstream down")))
        dest = destination(account(), name="Brand")
        response = compose(client_for(editor), destination=[str(dest["id"])], generate="1")
        assert response.status_code == 303
        assert one("SELECT body FROM social_platform_targets")["body"][:40] == CLEAN[:40]
        note = one("SELECT note FROM social_approvals ORDER BY id LIMIT 1")["note"]
        assert "fell back" in note and "Brand" in note

    def test_an_empty_draft_is_treated_as_a_failure(self, editor, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "k")
        monkeypatch.setattr(llm, "draft_content", lambda **kw: {"title": "t", "body": "   "})
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])], generate="1")
        assert one("SELECT body FROM social_platform_targets")["body"][:40] == CLEAN[:40]

    def test_drafting_is_skipped_without_a_key_even_if_asked_for(self, editor, monkeypatch):
        calls = []
        monkeypatch.setattr(llm, "draft_content",
                            lambda **kw: calls.append(1) or {"body": "x"})
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])], generate="1")
        assert calls == []

    def test_the_angle_is_passed_through(self, editor, monkeypatch):
        monkeypatch.setenv("XAI_API_KEY", "k")
        captured = {}

        def fake(topic, channel, angle=None, instruction=None):
            captured["angle"] = angle
            return {"title": "t", "body": "b"}

        monkeypatch.setattr(llm, "draft_content", fake)
        dest = destination(account())
        compose(client_for(editor), destination=[str(dest["id"])], generate="1",
                angle="educational")
        assert captured["angle"] == "educational"


# =============================================================================================
# the create_item contract
# =============================================================================================

class TestCreateItemDestinations:
    def test_the_same_destination_twice_is_refused(self, editor):
        dest = destination(account())
        entries = [{"destination_id": dest["id"], "platform": "telegram"}] * 2
        with pytest.raises(Exception, match="twice"):
            publishing.create_item(org_id=1, creator=editor, title="T", body=CLEAN,
                                   platforms=[], destinations=entries)

    def test_a_platform_without_recorded_limits_is_refused(self, editor):
        """A destination cannot be validated without them, so it cannot be created."""
        dest = destination(account())
        with pytest.raises(Exception, match="limits are recorded"):
            publishing.create_item(
                org_id=1, creator=editor, title="T", body=CLEAN, platforms=[],
                destinations=[{"destination_id": dest["id"], "platform": "myspace"}])

    def test_per_destination_title_and_options_are_stored(self, editor):
        dest = destination(account())
        publishing.create_item(
            org_id=1, creator=editor, title="Master", body=CLEAN, platforms=[],
            destinations=[{"destination_id": dest["id"], "platform": "telegram",
                           "title": "Per-destination", "body": "custom copy",
                           "options": {"telegram_silent": True}}])
        row = one("SELECT title, body, options FROM social_platform_targets")
        assert row["title"] == "Per-destination"
        assert row["body"] == "custom copy"
        assert row["options"] == {"telegram_silent": True}

    def test_the_platform_only_path_still_works(self, editor):
        """Every pre-destination caller keeps its behaviour."""
        item = publishing.create_item(org_id=1, creator=editor, title="T", body=CLEAN,
                                      platforms=["x", "telegram"])
        targets = q("SELECT platform, destination_id FROM social_platform_targets WHERE item_id = %s",
                    (item["id"],))
        assert {t["platform"] for t in targets} == {"x", "telegram"}
        assert all(t["destination_id"] is None for t in targets)

    def test_destinations_override_the_platforms_argument(self, editor):
        """Accepting both would let them disagree about what a target's platform is."""
        dest = destination(account())
        item = publishing.create_item(
            org_id=1, creator=editor, title="T", body=CLEAN, platforms=["x", "reddit"],
            destinations=[{"destination_id": dest["id"], "platform": "telegram"}])
        assert [t["platform"] for t in
                q("SELECT platform FROM social_platform_targets WHERE item_id = %s",
                  (item["id"],))] == ["telegram"]
