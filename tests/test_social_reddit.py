"""Reddit: integration modes, default-deny authorisation, community gates, manual export.

The brief's hardest requirement is here, and it is not a coding one: Reddit's rules for
commercial and automated use have changed repeatedly, so software cannot decide whether posting
is permitted. These tests assert that the code **refuses by default and acts on a recorded human
answer** instead of inferring one.

Four properties, each of which would be damaging to get wrong:

**Having credentials is not permission.** A client id, a secret and a refresh token put Reddit in
`manual` mode, not `api` mode. Only an explicit recorded approval moves it.

**Manual mode makes automated publishing impossible, not merely discouraged.** `readiness().ok`
is false, so `social.register()` leaves Reddit out of `publishing.CONNECTORS` and the gate refuses
with the platform's own note.

**Approved content is never silently dropped.** `manual_pack` produces everything a person needs,
with the community's rules beside the text.

**No grey-area workaround.** In manual mode `verify` does not fall back to Reddit's public `.json`
endpoints to read rules without credentials; it says the rules must be recorded by a person.
"""
import json
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

import secrets  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, connectors, main, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import reddit as rd  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="

CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_account_health, social_platform_post_data, social_approvals,
          social_platform_targets, social_destinations, social_content_items, social_accounts,
          media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("REDDIT_PUBLISH_ENABLED", "true")
    for name in ("REDDIT_CLIENT_ID", "REDDIT_CLIENT_SECRET", "REDDIT_REFRESH_TOKEN",
                 "REDDIT_COMMERCIAL_APPROVAL_STATUS"):
        monkeypatch.delenv(name, raising=False)
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def authorised(monkeypatch, status="approved"):
    """Put Reddit into `api` mode: credentials plus a recorded approval."""
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("REDDIT_REFRESH_TOKEN", "rtoken")
    monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", status)


def credentialled(monkeypatch):
    """Credentials but no recorded approval: still manual."""
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("REDDIT_REFRESH_TOKEN", "rtoken")


def user(email="mgr@vyomquant.in", role="manager"):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,1,'x') RETURNING id, email, name, role, org_id""",
              (email, email.split("@")[0], role))
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def manager():
    return user()


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def account():
    return one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name)
                  VALUES (1,'reddit','u_vyomquant','VyomQuant') RETURNING *""")


def destination(acct, sub="algotrading", *, confirmed=True, promotional=True, rules="",
                guidelines="", gap=0):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="reddit",
        external_destination_id=sub, destination_name=f"r/{sub}",
        destination_type="subreddit", connection_mode="api")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    if confirmed:
        social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    social.set_community_rules(
        dest["id"], 1, promotional_allowed=promotional, requires_moderator_approval=False,
        min_hours_between_posts=gap, rules_url=rules, guidelines=guidelines,
        allowed_content_types=["text", "link"])
    return social.destination(dest["id"], 1)


def approved_target(manager, dest, body=CLEAN, title="Why walk-forward testing matters"):
    item = publishing.create_item(org_id=1, creator=manager, title=title, body=body,
                                  platforms=["reddit"])
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'approved', body = %s, title = %s
          WHERE item_id = %s""",
      (dest["id"] if dest else None, dest["social_account_id"] if dest else None, body, title,
       item["id"]))
    return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))


class Api:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", data=None, headers=None, timeout=30,
                 platform="platform"):
        self.calls.append(url)
        reply = self.replies.pop(0) if self.replies else {}
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def api(monkeypatch):
    def install(*replies):
        fake = Api(*replies)
        monkeypatch.setattr(connectors, "_json_request", fake)
        monkeypatch.setattr(rd, "_token", lambda org_id=None: "access-token")
        return fake
    return install


# =============================================================================================
# modes and authorisation
# =============================================================================================

class TestMode:
    def test_switched_off_is_disabled(self, monkeypatch):
        monkeypatch.setenv("REDDIT_PUBLISH_ENABLED", "false")
        assert rd.mode() == "disabled"

    def test_no_credentials_is_manual(self):
        assert rd.mode() == "manual"

    def test_credentials_alone_are_not_permission(self, monkeypatch):
        """Having a client id says nothing about being permitted to use it commercially."""
        credentialled(monkeypatch)
        assert rd.mode() == "manual"

    @pytest.mark.parametrize("status", ["", "pending", "not_requested", "in review",
                                        "APPROVED-ish", "yes", "true", "1"])
    def test_only_an_explicit_approval_moves_it_to_api(self, monkeypatch, status):
        """An allowlist, so a typo or a hopeful value falls through to manual."""
        credentialled(monkeypatch)
        monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", status)
        assert rd.mode() == "manual"

    @pytest.mark.parametrize("status", ["approved", "APPROVED", "approved_2026-01-31",
                                        "  approved  "])
    def test_a_recorded_approval_enables_api_mode(self, monkeypatch, status):
        credentialled(monkeypatch)
        monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", status)
        assert rd.mode() == "api"

    def test_the_raw_status_is_preserved_for_display(self, monkeypatch):
        credentialled(monkeypatch)
        monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", "approved_2026-01-31")
        assert rd.approval_status() == ("approved_2026-01-31", True)

    def test_a_pending_status_is_shown_but_not_honoured(self, monkeypatch):
        monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", "pending")
        assert rd.approval_status() == ("pending", False)


class TestReadiness:
    def test_manual_mode_is_not_ready_for_automation(self):
        """Which is what keeps Reddit out of CONNECTORS entirely."""
        ready = rd.readiness()
        assert ready.ok is False
        assert ready.mode == "manual"

    def test_missing_credentials_are_named(self):
        detail = rd.readiness().detail
        assert "REDDIT_CLIENT_ID" in detail
        assert "nothing is sent automatically" in detail

    def test_an_unapproved_status_explains_the_variable_to_set(self, monkeypatch):
        credentialled(monkeypatch)
        monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", "pending")
        detail = rd.readiness().detail
        assert "REDDIT_COMMERCIAL_APPROVAL_STATUS" in detail
        assert "pending" in detail

    def test_being_switched_off_warns_about_verifying_terms_first(self, monkeypatch):
        monkeypatch.setenv("REDDIT_PUBLISH_ENABLED", "false")
        assert "not evidence that it is permitted now" in rd.readiness().detail

    def test_api_mode_warns_that_a_post_id_is_not_survival(self, monkeypatch):
        """Subreddit rules are not knowable in advance; removal arrives after a successful submit."""
        authorised(monkeypatch)
        ready = rd.readiness()
        assert ready.ok is True
        assert "not a promise the post survived" in ready.detail


class TestRegistry:
    def test_manual_mode_keeps_reddit_out_of_the_publishing_registry(self):
        social.register()
        assert "reddit" in social.PROVIDERS
        assert "reddit" not in publishing.CONNECTORS

    def test_api_mode_registers_it(self, monkeypatch):
        authorised(monkeypatch)
        social.register()
        assert publishing.CONNECTORS.get("reddit") is rd.publish

    def test_the_dashboard_can_still_describe_a_manual_platform(self):
        """The whole reason PROVIDERS and CONNECTORS are separate registries."""
        social.register()
        assert social.readiness("reddit").mode == "manual"


# =============================================================================================
# verification
# =============================================================================================

class TestVerify:
    def test_manual_mode_does_not_scrape_public_endpoints(self, manager, api):
        """The easy workaround, deliberately not taken."""
        fake = api({"data": {"subscribers": 1}})
        verdict = rd.verify(destination(account()))
        assert verdict.status == "unverified"
        assert "public endpoints" in verdict.detail
        assert fake.calls == []

    def test_manual_mode_asks_for_a_human_record(self, manager, api):
        api()
        assert "Read the community's rules" in rd.verify(destination(account())).detail

    def test_being_switched_off_is_reported(self, manager, monkeypatch):
        monkeypatch.setenv("REDDIT_PUBLISH_ENABLED", "false")
        assert rd.verify(destination(account())).status == "disabled"

    def test_api_mode_reads_the_subreddit_through_the_authorised_endpoint(self, manager, api,
                                                                          monkeypatch):
        authorised(monkeypatch)
        fake = api({"data": {"subscribers": 1200, "subreddit_type": "public"}})
        verdict = rd.verify(destination(account()))
        assert verdict.status == "active"
        assert "oauth.reddit.com" in fake.calls[0]
        assert "1200 subscribers" in verdict.detail

    def test_api_mode_still_says_the_recorded_rules_are_the_authority(self, manager, api,
                                                                      monkeypatch):
        authorised(monkeypatch)
        api({"data": {"subscribers": 5, "subreddit_type": "public"}})
        assert "rules recorded below are still the authority" in \
            rd.verify(destination(account())).detail

    def test_flair_requirements_are_surfaced(self, manager, api, monkeypatch):
        """A missing flair is a common silent removal."""
        authorised(monkeypatch)
        api({"data": {"subscribers": 5, "link_flair_enabled": True,
                      "submission_type": "any"}})
        assert "flair" in rd.verify(destination(account())).detail

    def test_a_restricted_subreddit_is_flagged(self, manager, api, monkeypatch):
        authorised(monkeypatch)
        api({"data": {"subscribers": 5, "subreddit_type": "restricted"}})
        assert "restricted" in rd.verify(destination(account())).detail

    def test_an_unresolvable_subreddit_needs_attention(self, manager, api, monkeypatch):
        authorised(monkeypatch)
        api({})
        verdict = rd.verify(destination(account()))
        assert verdict.status == "needs_permission"
        assert "did not resolve" in verdict.detail

    def test_a_rejected_credential_is_reported(self, manager, api, monkeypatch):
        authorised(monkeypatch)
        api(connectors.ConnectorError("Reddit rejected the credential (HTTP 401)."))
        assert rd.verify(destination(account())).status == "needs_permission"


# =============================================================================================
# the community gates
# =============================================================================================

class TestCommunityGates:
    def test_manual_mode_refuses_to_publish_and_points_at_the_export(self, manager, api):
        fake = api()
        result = rd.publish(approved_target(manager, destination(account())), None)
        assert "manual" in result["error"]
        assert "Export this destination" in result["error"]
        assert fake.calls == []

    def test_an_unconfirmed_community_is_refused(self, manager, api, monkeypatch):
        """Membership of a subreddit is not permission to promote in it."""
        authorised(monkeypatch)
        fake = api()
        dest = destination(account(), confirmed=False)
        result = rd.publish(approved_target(manager, dest), dest)
        assert "confirmed" in result["error"]
        assert fake.calls == []

    def test_a_community_that_forbids_promotion_is_refused(self, manager, api, monkeypatch):
        authorised(monkeypatch)
        fake = api()
        dest = destination(account(), promotional=False)
        result = rd.publish(approved_target(manager, dest), dest)
        assert "promotional" in result["error"]
        assert fake.calls == []

    def test_the_frequency_window_is_enforced(self, manager, api, monkeypatch):
        authorised(monkeypatch)
        fake = api()
        dest = destination(account(), gap=24)
        q("UPDATE social_destinations SET last_posted_at = now() - interval '2 hours' "
          "WHERE id = %s", (dest["id"],))
        dest = social.destination(dest["id"], 1)
        result = rd.publish(approved_target(manager, dest), dest)
        assert "every 24h" in result["error"]
        assert fake.calls == []

    def test_mass_cross_posting_is_refused(self, manager, api, monkeypatch):
        """Part 4.4: substantially the same promotional text across communities."""
        authorised(monkeypatch)
        acct = account()
        first = destination(acct, sub="algotrading")
        second = destination(acct, sub="quant")
        published = approved_target(manager, first)
        q("""UPDATE social_platform_targets SET status = 'published', published_at = now()
              WHERE id = %s""", (published["id"],))

        fake = api()
        result = rd.publish(approved_target(manager, second), second)
        assert "mass cross-posting" in result["error"]
        assert fake.calls == []

    def test_a_missing_title_is_refused(self, manager, api, monkeypatch):
        authorised(monkeypatch)
        fake = api()
        dest = destination(account())
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET title = '' WHERE id = %s", (target["id"],))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert "requires a title" in rd.publish(target, dest)["error"]
        assert fake.calls == []

    def test_a_clean_post_reaches_the_submit_path(self, manager, monkeypatch):
        """The gates run in front of the submit, which now lives in this module."""
        authorised(monkeypatch)
        seen = []
        monkeypatch.setattr(rd, "_submit",
                            lambda t, sr: seen.append(t["id"]) or
                            {"external_post_id": "t3_abc",
                             "external_url": "https://reddit.com/r/x/comments/abc"})
        dest = destination(account())
        target = approved_target(manager, dest)
        result = rd.publish(target, dest)
        assert result["external_post_id"] == "t3_abc"
        assert seen == [target["id"]]

    def test_a_published_post_is_recorded_and_advances_the_clock(self, manager, monkeypatch):
        authorised(monkeypatch)
        monkeypatch.setattr(rd, "_submit",
                            lambda t, sr: {"external_post_id": "t3_abc", "external_url": "u"})
        dest = destination(account())
        target = approved_target(manager, dest)
        rd.publish(target, dest)
        assert [r["provider_post_id"] for r in social.posts_of(target["id"])] == ["t3_abc"]
        assert social.destination(dest["id"], 1)["last_posted_at"] is not None

    def test_a_refused_submit_records_nothing(self, manager, monkeypatch):
        authorised(monkeypatch)
        monkeypatch.setattr(rd, "_submit",
                            lambda t, sr: {"error": "Reddit refused the post."})
        dest = destination(account())
        target = approved_target(manager, dest)
        assert "refused" in rd.publish(target, dest)["error"]
        assert social.posts_of(target["id"]) == []
        assert social.destination(dest["id"], 1)["last_posted_at"] is None


# =============================================================================================
# the manual pack
# =============================================================================================

class TestManualPack:
    def test_it_carries_the_text_the_operator_must_paste(self, manager):
        dest = destination(account())
        pack = rd.manual_pack(approved_target(manager, dest), dest)
        assert pack["title"] == "Why walk-forward testing matters"
        assert pack["body"] == CLEAN
        assert pack["subreddit"] == "algotrading"

    def test_it_carries_the_submit_url(self, manager):
        dest = destination(account())
        pack = rd.manual_pack(approved_target(manager, dest), dest)
        assert pack["submit_url"] == "https://www.reddit.com/r/algotrading/submit"

    def test_it_carries_the_community_rules_beside_the_text(self, manager):
        """Separating them is how a promotional post lands where they are forbidden."""
        dest = destination(account(), rules="https://reddit.com/r/x/about/rules",
                           guidelines="No referral links.")
        pack = rd.manual_pack(approved_target(manager, dest), dest)
        assert pack["rules_url"] == "https://reddit.com/r/x/about/rules"
        assert pack["guidelines"] == "No referral links."
        assert pack["promotional_allowed"] is True

    def test_it_reports_the_current_mode(self, manager):
        dest = destination(account())
        assert rd.manual_pack(approved_target(manager, dest), dest)["mode"] == "manual"

    def test_it_warns_when_the_community_forbids_promotion(self, manager):
        dest = destination(account(), promotional=False)
        pack = rd.manual_pack(approved_target(manager, dest), dest)
        assert any("promotional" in w for w in pack["warnings"])

    def test_it_warns_when_nobody_confirmed_posting(self, manager):
        dest = destination(account(), confirmed=False)
        pack = rd.manual_pack(approved_target(manager, dest), dest)
        assert any("confirmed" in w for w in pack["warnings"])

    def test_it_warns_about_an_over_length_title(self, manager):
        dest = destination(account())
        target = approved_target(manager, dest, title="t" * 320)
        q("UPDATE social_platform_targets SET title = %s WHERE id = %s",
          ("t" * 320, target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert any("300" in w for w in rd.manual_pack(target, dest)["warnings"])

    def test_it_copes_with_no_destination(self, manager):
        pack = rd.manual_pack(approved_target(manager, None), None)
        assert pack["subreddit"] == ""
        assert any("no destination" in w for w in pack["warnings"])

    def test_it_names_the_media_to_attach(self, manager):
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,'image','upload','chart.png','image/png',2048,'s','k','{}')
                       RETURNING id""")
        dest = destination(account())
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["reddit"], asset_id=asset["id"])
        q("""UPDATE social_platform_targets SET destination_id = %s WHERE item_id = %s""",
          (dest["id"], item["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        assert rd.manual_pack(target, dest)["media"]["filename"] == "chart.png"


class TestExportPage:
    def test_it_renders_the_text_and_the_rules(self, manager):
        dest = destination(account(), rules="https://reddit.com/r/x/about/rules",
                           guidelines="No referral links.")
        target = approved_target(manager, dest)
        page = client_for(manager).get(f"/admin/social/export/{target['id']}").text
        assert "Why walk-forward testing matters" in page
        assert "No referral links." in page
        assert "about/rules" in page

    def test_it_says_nothing_is_sent_automatically(self, manager):
        dest = destination(account())
        target = approved_target(manager, dest)
        page = client_for(manager).get(f"/admin/social/export/{target['id']}").text
        assert "nothing is sent automatically" in page
        assert "does not mark anything published" in page

    def test_it_shows_the_blocking_warning(self, manager):
        dest = destination(account(), promotional=False)
        target = approved_target(manager, dest)
        page = client_for(manager).get(f"/admin/social/export/{target['id']}").text
        assert "NOT allowed" in page

    def test_another_organisations_target_is_not_exportable(self, manager):
        dest = destination(account())
        target = approved_target(manager, dest)
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                          VALUES ('out@o.test','out','owner',%s,'x')
                          RETURNING id, email, name, role, org_id""", (other["id"],))
        assert client_for(outsider).get(
            f"/admin/social/export/{target['id']}").status_code == 404

    def test_a_platform_without_an_export_says_so(self, manager):
        """Only Reddit has one, because only Reddit may lack an authorised route."""
        acct = one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name)
                      VALUES (1,'discord','d','D') RETURNING *""")
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        page = client_for(manager).get(f"/admin/social/export/{target['id']}").text
        assert "no manual export" in page

    def test_a_viewer_can_reach_it(self, manager):
        """The person posting by hand is often not the person who approved it."""
        dest = destination(account())
        target = approved_target(manager, dest)
        viewer = user("vw@vyomquant.in", "viewer")
        assert client_for(viewer).get(
            f"/admin/social/export/{target['id']}").status_code == 200


class TestThroughTheGate:
    def test_manual_mode_refuses_at_the_dispatcher_with_the_platform_note(self, manager):
        """No connector registered means the gate explains, rather than the provider."""
        dest = destination(account())
        target = approved_target(manager, dest)
        social.register()
        try:
            publishing.publish_target(target["id"])
        except RuntimeError as exc:
            assert "Reddit connector is configured" in str(exc)
        else:
            pytest.fail("expected the dispatcher to refuse")

    def test_an_unapproved_target_is_refused_before_the_gates(self, manager, monkeypatch):
        authorised(monkeypatch)
        calls = []
        monkeypatch.setattr(rd, "_submit",
                            lambda t, sr: calls.append(t) or {"external_post_id": "x"})
        dest = destination(account())
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["reddit"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("""UPDATE social_platform_targets SET destination_id = %s, account_id = %s
              WHERE id = %s""", (dest["id"], dest["social_account_id"], target["id"]))
        social.register()
        assert "refused" in publishing.publish_target(target["id"])
        assert calls == []

    def test_an_approved_target_publishes_in_api_mode(self, manager, monkeypatch):
        authorised(monkeypatch)
        monkeypatch.setattr(rd, "_submit",
                            lambda t, sr: {"external_post_id": "t3_abc",
                                           "external_url": "https://reddit.com/x"})
        dest = destination(account())
        target = approved_target(manager, dest)
        social.register()
        assert publishing.publish_target(target["id"]).get("published") == "reddit"
        row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert row["status"] == "published"
