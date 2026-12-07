"""Metrics, attribution and the two sweeps.

The property these tests exist to protect is requirement 12.2: **an unavailable metric must never
read as a zero.** Three states have to stay distinguishable, and only one of them is a number:

    available, {"likes": 0}   the platform says nobody liked it
    unavailable, with reason  the platform will not say, and why
    no row at all             nobody has looked yet

Telegram is the case that makes this real. The Bot API has no method returning a past message's
views or reactions, so its provider has no `metrics` callable and collection reports that in
words. Reporting 0 views on a channel post that thousands saw would be a fabricated analytic.

The sweeps are tested for the two things that would hurt: that they are cheap and idempotent
(they run on every tick, and a tick can fire more often than its cron), and that they do not
enqueue work for platforms whose providers cannot do it.
"""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, connectors, jobs, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import discord, reddit as rd, sweeps  # noqa: E402
from growth_api.app.social import telegram as tg, x  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw")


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
    for name in ("SOCIAL_HEALTH_INTERVAL_HOURS", "SOCIAL_HEALTH_BATCH",
                 "SOCIAL_ANALYTICS_BATCH", "SOCIAL_ANALYTICS_HORIZON_DAYS",
                 "DISCORD_BOT_TOKEN", "X_COMMUNITY_ID"):
        monkeypatch.delenv(name, raising=False)
    # Every platform on, so readiness is not the thing under test here.
    monkeypatch.setenv("DISCORD_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tg")
    monkeypatch.setenv("X_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("X_CLIENT_ID", "cid")
    monkeypatch.setenv("X_CLIENT_SECRET", "cs")
    monkeypatch.setenv("X_REFRESH_TOKEN", "rt")
    monkeypatch.setenv("X_USD_PER_POST", "0.01")
    monkeypatch.setenv("REDDIT_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("REDDIT_CLIENT_ID", "cid")
    monkeypatch.setenv("REDDIT_CLIENT_SECRET", "cs")
    monkeypatch.setenv("REDDIT_REFRESH_TOKEN", "rt")
    monkeypatch.setenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", "approved")
    monkeypatch.setattr(connectors, "_x_token", lambda org_id=None: "xtok")
    monkeypatch.setattr(rd, "_token", lambda org_id=None: "rtok")
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user():
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES ('mgr@vyomquant.in','mgr','manager',1,'x')
                 RETURNING id, email, name, role, org_id""")
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def manager():
    return user()


def account(platform="x", external_id="vq", identity=""):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, identity_key)
                  VALUES (1,%s,%s,'VQ',%s) RETURNING *""", (platform, external_id, identity))


def destination(acct, external="vq", name="#news", confirmed=True):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform=acct["platform"],
        external_destination_id=external, destination_name=name,
        connection_mode="bot" if acct["platform"] in ("discord", "telegram") else "api")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    if confirmed:
        social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def published_target(manager, dest, *, post_ids=("1001",), platform=None, age_hours=2):
    platform = platform or dest["platform"]
    item = publishing.create_item(org_id=1, creator=manager, title="Launch note", body=CLEAN,
                                  platforms=[platform])
    target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'published',
                published_at = now() - make_interval(hours => %s), external_post_id = %s
          WHERE id = %s""",
      (dest["id"], dest["social_account_id"], age_hours, post_ids[0], target["id"]))
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
    for index, pid in enumerate(post_ids):
        social.record_post(target, sequence=index, provider_post_id=pid,
                           response_metadata={"channel_id": dest["external_destination_id"]})
    return target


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
        return fake
    return install


# =============================================================================================
# storage: available versus zero versus unknown
# =============================================================================================

class TestRecording:
    def test_an_available_zero_is_stored_as_a_number(self, manager):
        target = published_target(manager, destination(account()))
        row = social.record_metrics(target, social.Metrics(True, values={"likes": 0}))
        assert row["available"] is True
        assert row["metrics"] == {"likes": 0}

    def test_an_unavailable_result_is_stored_with_its_reason(self, manager):
        """Not skipped: the reason is the answer to 'why is this column empty'."""
        target = published_target(manager, destination(account()))
        row = social.record_metrics(
            target, social.Metrics(False, "X does not expose this on the current tier."))
        assert row["available"] is False
        assert "current tier" in row["unavailable_reason"]
        assert row["metrics"] == {}

    def test_nobody_having_looked_is_a_third_state(self, manager):
        target = published_target(manager, destination(account()))
        assert social.latest_metrics(target["id"]) is None

    def test_the_latest_collection_wins_and_history_is_kept(self, manager):
        target = published_target(manager, destination(account()))
        social.record_metrics(target, social.Metrics(True, values={"likes": 1}))
        social.record_metrics(target, social.Metrics(True, values={"likes": 9}))
        assert social.latest_metrics(target["id"])["metrics"] == {"likes": 9}
        rows = q("SELECT id FROM social_post_metrics WHERE target_id = %s", (target["id"],))
        assert len(rows) == 2

    @pytest.mark.parametrize("values,expected", [
        ({"likes": 3}, {"likes": 3}),
        ({"likes": 3.7}, {"likes": 3}),
        ({"flag": True}, {}),
        ({"text": "many"}, {}),
        ({"score": -12}, {"score": -12}),
    ])
    def test_only_integers_are_stored(self, manager, values, expected):
        """A provider cannot put a string where a number is read."""
        target = published_target(manager, destination(account()))
        assert social.record_metrics(target, social.Metrics(True, values=values))["metrics"] \
            == expected

    def test_the_platform_travels_with_the_row(self, manager):
        target = published_target(manager, destination(account()))
        assert social.record_metrics(target, social.Metrics(True))["platform"] == "x"


class TestCollectDispatch:
    def test_an_unregistered_platform_is_unavailable(self, manager):
        target = published_target(manager, destination(account()))
        social.PROVIDERS.clear()
        result = social.collect_metrics(target)
        assert result.available is False
        assert "no x provider is registered" in result.reason.lower()

    def test_telegram_reports_that_it_has_no_metrics_route(self, manager):
        """The Bot API has no method for a past message's views or reactions."""
        social.register()
        acct = account(platform="telegram", external_id="@vq")
        target = published_target(manager, destination(acct, external="@vq"))
        result = social.collect_metrics(target)
        assert result.available is False
        assert "no engagement metrics" in result.reason

    def test_an_unconfigured_platform_says_so_rather_than_failing(self, manager, monkeypatch):
        social.register()
        target = published_target(manager, destination(account()))
        monkeypatch.setenv("X_PUBLISH_ENABLED", "false")
        social.register()
        result = social.collect_metrics(target)
        assert result.available is False
        assert "not configured" in result.reason

    def test_a_provider_that_raises_becomes_an_unavailable_result(self, manager, monkeypatch):
        social.register()
        target = published_target(manager, destination(account()))
        monkeypatch.setattr(x, "metrics",
                            lambda t, d=None: (_ for _ in ()).throw(ValueError("boom")))
        social.PROVIDERS["x"] = social.Provider(
            key="x", label="X", publish=x.publish, readiness=x.readiness, metrics=x.metrics)
        result = social.collect_metrics(target)
        assert result.available is False
        assert "ValueError" in result.reason


# =============================================================================================
# per-platform collectors
# =============================================================================================

class TestXMetrics:
    def test_a_thread_is_summed_across_its_posts(self, manager, api):
        """A thread is one piece of content; five rows of likes answers nothing."""
        target = published_target(manager, destination(account()), post_ids=("1", "2"))
        api({"data": [{"id": "1", "public_metrics": {"like_count": 3, "reply_count": 1}},
                      {"id": "2", "public_metrics": {"like_count": 4, "reply_count": 2}}]})
        result = x.metrics(target)
        assert result.available is True
        assert result.values["like_count"] == 7
        assert result.values["reply_count"] == 3
        assert result.values["posts_measured"] == 2

    def test_no_recorded_post_is_unavailable(self, manager, api):
        dest = destination(account())
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["x"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        assert x.metrics(target).available is False

    def test_an_empty_reply_is_unavailable_not_zero(self, manager, api):
        target = published_target(manager, destination(account()))
        api({"data": []})
        result = x.metrics(target)
        assert result.available is False
        assert "deleted" in result.reason

    def test_posts_without_public_metrics_report_the_access_tier(self, manager, api):
        target = published_target(manager, destination(account()))
        api({"data": [{"id": "1001"}]})
        result = x.metrics(target)
        assert result.available is False
        assert "access tier" in result.reason

    def test_a_rejected_credential_is_unavailable_with_the_reason(self, manager, api):
        target = published_target(manager, destination(account()))
        api(connectors.ConnectorError("X rejected the credential (HTTP 401)."))
        result = x.metrics(target)
        assert result.available is False
        assert "401" in result.reason


class TestRedditMetrics:
    def test_manual_mode_has_no_authorised_route(self, manager, api, monkeypatch):
        monkeypatch.delenv("REDDIT_COMMERCIAL_APPROVAL_STATUS", raising=False)
        acct = account(platform="reddit", external_id="u_vq")
        target = published_target(manager, destination(acct, external="algotrading"),
                                  post_ids=("t3_abc",))
        fake = api({"data": {"children": []}})
        result = rd.metrics(target)
        assert result.available is False
        assert "manual mode" in result.reason
        assert fake.calls == []

    def test_score_and_comments_are_collected(self, manager, api):
        acct = account(platform="reddit", external_id="u_vq")
        target = published_target(manager, destination(acct, external="algotrading"),
                                  post_ids=("t3_abc",))
        api({"data": {"children": [{"data": {"score": 42, "num_comments": 7,
                                             "upvote_ratio": 0.93}}]}})
        result = rd.metrics(target)
        assert result.values["score"] == 42
        assert result.values["comments"] == 7
        assert result.values["upvote_ratio_pct"] == 93

    def test_a_negative_score_is_preserved(self, manager, api):
        """Upvotes minus downvotes; a post being downvoted is the signal worth seeing."""
        acct = account(platform="reddit", external_id="u_vq")
        target = published_target(manager, destination(acct, external="algotrading"),
                                  post_ids=("t3_abc",))
        api({"data": {"children": [{"data": {"score": -15}}]}})
        assert rd.metrics(target).values["score"] == -15

    def test_removal_and_locking_are_visible(self, manager, api):
        """A submit can succeed and a moderator remove the post minutes later."""
        acct = account(platform="reddit", external_id="u_vq")
        target = published_target(manager, destination(acct, external="algotrading"),
                                  post_ids=("t3_abc",))
        api({"data": {"children": [{"data": {"score": 1, "removed_by_category": "moderator",
                                             "locked": True}}]}})
        values = rd.metrics(target).values
        assert values["removed"] == 1
        assert values["locked"] == 1

    def test_a_bare_id_is_prefixed(self, manager, api):
        acct = account(platform="reddit", external_id="u_vq")
        target = published_target(manager, destination(acct, external="algotrading"),
                                  post_ids=("abc",))
        fake = api({"data": {"children": [{"data": {"score": 1}}]}})
        rd.metrics(target)
        assert "id=t3_abc" in fake.calls[0]

    def test_a_deleted_post_is_unavailable(self, manager, api):
        acct = account(platform="reddit", external_id="u_vq")
        target = published_target(manager, destination(acct, external="algotrading"),
                                  post_ids=("t3_abc",))
        api({"data": {"children": []}})
        result = rd.metrics(target)
        assert result.available is False
        assert "deleted" in result.reason


class TestDiscordMetrics:
    def test_a_webhook_destination_cannot_read(self, manager, monkeypatch):
        """A webhook URL is permission to write to one channel and nothing else."""
        acct = account(platform="discord", external_id="bot")
        target = published_target(manager, destination(acct, external="555"))
        result = discord.metrics(target)
        assert result.available is False
        assert "only write" in result.reason
        assert "DISCORD_BOT_TOKEN" in result.reason

    def test_the_bot_collects_reaction_totals(self, manager, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bt")
        acct = account(platform="discord", external_id="bot")
        target = published_target(manager, destination(acct, external="555"))
        monkeypatch.setattr(discord, "_request",
                            lambda *a, **k: {"reactions": [{"count": 4}, {"count": 2}],
                                             "thread": {"message_count": 3}})
        result = discord.metrics(target)
        assert result.values["reactions"] == 6
        assert result.values["reaction_kinds"] == 2
        assert result.values["thread_replies"] == 3

    def test_no_reactions_is_an_available_zero(self, manager, monkeypatch):
        """Distinct from unavailable: the bot read the message and nobody reacted."""
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bt")
        acct = account(platform="discord", external_id="bot")
        target = published_target(manager, destination(acct, external="555"))
        monkeypatch.setattr(discord, "_request", lambda *a, **k: {"reactions": []})
        result = discord.metrics(target)
        assert result.available is True
        assert result.values["reactions"] == 0

    def test_a_rate_limit_is_unavailable_with_the_wait(self, manager, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bt")
        acct = account(platform="discord", external_id="bot")
        target = published_target(manager, destination(acct, external="555"))
        monkeypatch.setattr(discord, "_request",
                            lambda *a, **k: (_ for _ in ()).throw(
                                discord.RateLimited("rate-limited, 7s", 7.0)))
        result = discord.metrics(target)
        assert result.available is False
        assert "7" in result.reason


# =============================================================================================
# attribution
# =============================================================================================

class TestUtm:
    def _target(self, manager, dest):
        return published_target(manager, dest)

    def test_the_platform_is_the_source(self, manager):
        target = self._target(manager, destination(account()))
        url = social.utm_url("https://vyomquant.in/start", target)
        assert "utm_source=x" in url
        assert "utm_medium=organic_social" in url

    def test_the_destination_is_the_content(self, manager):
        dest = destination(account(), name="#announcements")
        url = social.utm_url("https://vyomquant.in/start", self._target(manager, dest), dest)
        assert "utm_content=announcements" in url

    def test_the_marketing_identity_rides_in_the_term(self, manager):
        """The three identities exist so their performance can be compared."""
        acct = account(identity="vyomquant_algo")
        dest = destination(acct)
        url = social.utm_url("https://vyomquant.in/start", self._target(manager, dest), dest,
                             acct)
        assert "utm_term=vyomquant-algo" in url

    def test_the_campaign_carries_the_item_id(self, manager):
        """Two campaigns are routinely titled the same thing a month apart."""
        target = self._target(manager, destination(account()))
        url = social.utm_url("https://vyomquant.in/start", target)
        assert f"utm_campaign=launch-note-{target['item_id']}" in url

    def test_existing_parameters_are_preserved(self, manager):
        target = self._target(manager, destination(account()))
        url = social.utm_url("https://vyomquant.in/start?plan=pro", target)
        assert "plan=pro" in url

    def test_existing_utm_parameters_are_replaced_not_duplicated(self, manager):
        target = self._target(manager, destination(account()))
        url = social.utm_url("https://vyomquant.in/s?utm_source=old", target)
        assert url.count("utm_source=") == 1
        assert "old" not in url

    def test_calling_it_twice_is_stable(self, manager):
        target = self._target(manager, destination(account()))
        once = social.utm_url("https://vyomquant.in/start", target)
        assert social.utm_url(once, target) == once

    def test_the_fragment_and_path_survive(self, manager):
        target = self._target(manager, destination(account()))
        url = social.utm_url("https://vyomquant.in/a/b#pricing", target)
        assert "/a/b" in url and url.endswith("#pricing")

    def test_an_empty_base_url_yields_nothing(self, manager):
        target = self._target(manager, destination(account()))
        assert social.utm_url("", target) == ""

    def test_the_tracked_url_is_recorded_against_the_destination(self, manager):
        target = self._target(manager, destination(account()))
        social.set_tracked_url(target["id"], 1, "https://vyomquant.in/x?utm_source=x")
        assert one("SELECT tracked_url FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["tracked_url"].endswith("utm_source=x")

    def test_recording_is_scoped_to_the_organisation(self, manager):
        target = self._target(manager, destination(account()))
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        social.set_tracked_url(target["id"], other["id"], "https://evil.test")
        assert one("SELECT tracked_url FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["tracked_url"] == ""


# =============================================================================================
# the sweeps
# =============================================================================================

class TestHealthSweep:
    def test_a_new_destination_is_due_immediately(self, manager):
        """Rather than waiting out an interval it never started."""
        social.register()
        dest = destination(account(platform="discord", external_id="bot"), external="555")
        q("UPDATE social_destinations SET last_reviewed_at = NULL WHERE id = %s", (dest["id"],))
        assert sweeps.sweep_health() == 1
        assert q("SELECT 1 FROM jobs WHERE kind = 'social_account_health_check'") != []

    def test_a_recently_checked_destination_is_not_due(self, manager):
        social.register()
        destination(account(platform="discord", external_id="bot"), external="555")
        # `confirm_posting` sets last_reviewed_at, so this one was just checked.
        assert sweeps.sweep_health() == 0

    def test_the_interval_is_configurable(self, manager, monkeypatch):
        social.register()
        dest = destination(account(platform="discord", external_id="bot"), external="555")
        q("""UPDATE social_destinations SET last_reviewed_at = now() - interval '3 hours'
              WHERE id = %s""", (dest["id"],))
        monkeypatch.setenv("SOCIAL_HEALTH_INTERVAL_HOURS", "24")
        assert sweeps.sweep_health() == 0
        monkeypatch.setenv("SOCIAL_HEALTH_INTERVAL_HOURS", "1")
        assert sweeps.sweep_health() == 1

    def test_running_twice_queues_the_work_once(self, manager):
        """A tick can fire more often than its cron."""
        social.register()
        dest = destination(account(platform="discord", external_id="bot"), external="555")
        q("UPDATE social_destinations SET last_reviewed_at = NULL WHERE id = %s", (dest["id"],))
        sweeps.sweep_health()
        sweeps.sweep_health()
        assert len(q("SELECT id FROM jobs WHERE kind = 'social_account_health_check'")) == 1

    def test_a_disabled_destination_is_never_swept(self, manager):
        social.register()
        dest = destination(account(platform="discord", external_id="bot"), external="555")
        q("""UPDATE social_destinations SET status = 'disabled', last_reviewed_at = NULL
              WHERE id = %s""", (dest["id"],))
        assert sweeps.sweep_health() == 0

    def test_a_platform_with_no_verifier_is_not_swept(self, manager):
        """Otherwise the health history fills with honest 'cannot check' noise."""
        social.register()
        # Quora has no provider (it has no posting API), so nothing can verify it. YouTube and
        # then Pinterest were the example until each gained one.
        acct = one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name)
                      VALUES (1,'quora','P1','PIN') RETURNING *""")
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="quora",
                                         external_destination_id="P1")
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
        assert sweeps.sweep_health() == 0

    def test_the_batch_size_bounds_one_tick(self, manager, monkeypatch):
        social.register()
        acct = account(platform="discord", external_id="bot")
        for n in range(4):
            dest = social.create_destination(
                org_id=1, account_id=acct["id"], platform="discord",
                external_destination_id=f"ch{n}", connection_mode="bot")
            q("""UPDATE social_destinations SET status = 'active', last_reviewed_at = NULL
                  WHERE id = %s""", (dest["id"],))
        monkeypatch.setenv("SOCIAL_HEALTH_BATCH", "2")
        assert sweeps.sweep_health() == 2


class TestHealthHandler:
    @staticmethod
    def _verdict(monkeypatch, verdict):
        """Replace the provider's verifier through `discord.PROVIDER`.

        Patching `discord.verify` does not work and the reason is worth knowing: `PROVIDER` is a
        frozen dataclass built at import, so its `verify` field holds the original function
        object and `register()` copies that into `PROVIDERS` on every call. Patching the module
        attribute leaves the captured reference untouched. Replacing `PROVIDER` is what the
        registry actually reads.
        """
        import dataclasses

        monkeypatch.setattr(discord, "PROVIDER",
                            dataclasses.replace(discord.PROVIDER,
                                                verify=lambda d: verdict))

    def test_it_records_a_verdict_and_a_health_row(self, manager, monkeypatch):
        acct = account(platform="discord", external_id="bot")
        dest = destination(acct, external="555")
        self._verdict(monkeypatch, social.Verdict("active", "ok", ("send_messages",)))
        result = sweeps.health_check_job({"payload": {"destination_id": dest["id"]}})
        assert result["status"] == "active"
        assert one("""SELECT 1 FROM social_account_health WHERE account_id = %s""",
                   (acct["id"],)) is not None

    def test_a_bad_verdict_is_recorded_too(self, manager, monkeypatch):
        """'When did this start failing' is unanswerable from an overwritten column."""
        acct = account(platform="discord", external_id="bot")
        dest = destination(acct, external="555")
        self._verdict(monkeypatch, social.Verdict("needs_permission", "bot was removed"))
        sweeps.health_check_job({"payload": {"destination_id": dest["id"]}})
        row = one("""SELECT health_status, detail FROM social_account_health
                      WHERE account_id = %s ORDER BY checked_at DESC LIMIT 1""", (acct["id"],))
        assert row["health_status"] == "degraded"
        assert "removed" in row["detail"]

    def test_the_destination_status_follows_the_verdict(self, manager, monkeypatch):
        acct = account(platform="discord", external_id="bot")
        dest = destination(acct, external="555")
        self._verdict(monkeypatch, social.Verdict("needs_permission", "bot was removed"))
        sweeps.health_check_job({"payload": {"destination_id": dest["id"]}})
        assert social.destination(dest["id"], 1)["status"] == "needs_permission"

    def test_a_vanished_destination_is_skipped_not_failed(self, manager):
        assert "skipped" in sweeps.health_check_job({"payload": {"destination_id": 99999}})

    def test_a_payload_without_an_id_is_skipped(self, manager):
        assert "skipped" in sweeps.health_check_job({"payload": {}})


class TestAnalyticsSweep:
    def test_a_published_post_is_due(self, manager):
        social.register()
        published_target(manager, destination(account()))
        assert sweeps.sweep_analytics() == 1

    def test_an_unpublished_target_is_never_due(self, manager):
        social.register()
        dest = destination(account())
        publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                               platforms=["x"])
        assert sweeps.sweep_analytics() == 0

    def test_a_recent_post_is_collected_hourly(self, manager):
        social.register()
        target = published_target(manager, destination(account()), age_hours=2)
        q("""INSERT INTO social_post_metrics (org_id, target_id, platform, available,
                                              collected_at)
             VALUES (1,%s,'x',true, now() - interval '10 minutes')""", (target["id"],))
        assert sweeps.sweep_analytics() == 0
        q("""UPDATE social_post_metrics SET collected_at = now() - interval '2 hours'
              WHERE target_id = %s""", (target["id"],))
        assert sweeps.sweep_analytics() == 1

    def test_a_week_old_post_is_collected_daily(self, manager):
        social.register()
        target = published_target(manager, destination(account()), age_hours=24 * 4)
        q("""INSERT INTO social_post_metrics (org_id, target_id, platform, available,
                                              collected_at)
             VALUES (1,%s,'x',true, now() - interval '3 hours')""", (target["id"],))
        assert sweeps.sweep_analytics() == 0
        q("""UPDATE social_post_metrics SET collected_at = now() - interval '2 days'
              WHERE target_id = %s""", (target["id"],))
        assert sweeps.sweep_analytics() == 1

    def test_past_the_horizon_nothing_is_collected(self, manager, monkeypatch):
        """Which is also what stops the metrics table growing without bound."""
        social.register()
        published_target(manager, destination(account()), age_hours=24 * 60)
        assert sweeps.sweep_analytics() == 0

    def test_the_horizon_is_configurable(self, manager, monkeypatch):
        social.register()
        published_target(manager, destination(account()), age_hours=24 * 60)
        monkeypatch.setenv("SOCIAL_ANALYTICS_HORIZON_DAYS", "90")
        assert sweeps.sweep_analytics() == 1

    def test_a_platform_with_no_metrics_route_is_not_swept(self, manager):
        social.register()
        acct = account(platform="telegram", external_id="@vq")
        published_target(manager, destination(acct, external="@vq"))
        assert sweeps.sweep_analytics() == 0

    def test_running_twice_queues_the_work_once(self, manager):
        social.register()
        published_target(manager, destination(account()))
        sweeps.sweep_analytics()
        sweeps.sweep_analytics()
        assert len(q("SELECT id FROM jobs WHERE kind = 'social_analytics_sync'")) == 1


class TestAnalyticsHandler:
    def test_it_stores_an_available_result(self, manager, api):
        social.register()
        target = published_target(manager, destination(account()))
        api({"data": [{"id": "1001", "public_metrics": {"like_count": 5}}]})
        result = sweeps.analytics_sync_job({"payload": {"target_id": target["id"]}})
        assert result["available"] is True
        assert social.latest_metrics(target["id"])["metrics"]["like_count"] == 5

    def test_it_stores_an_unavailable_result_with_the_reason(self, manager):
        social.register()
        acct = account(platform="telegram", external_id="@vq")
        target = published_target(manager, destination(acct, external="@vq"))
        result = sweeps.analytics_sync_job({"payload": {"target_id": target["id"]}})
        assert result["available"] is False
        row = social.latest_metrics(target["id"])
        assert row["available"] is False
        assert "no engagement metrics" in row["unavailable_reason"]

    def test_an_unpublished_target_is_skipped(self, manager):
        social.register()
        dest = destination(account())
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["x"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        assert "skipped" in sweeps.analytics_sync_job({"payload": {"target_id": target["id"]}})
        assert social.latest_metrics(target["id"]) is None

    def test_a_vanished_target_is_skipped_not_failed(self, manager):
        assert "skipped" in sweeps.analytics_sync_job({"payload": {"target_id": 99999}})


class TestWiring:
    def test_both_handlers_are_registered(self):
        jobs.register_handlers()
        assert "social_account_health_check" in jobs.HANDLERS
        assert "social_analytics_sync" in jobs.HANDLERS

    def test_both_sweeps_are_producers(self):
        assert ("social.sweeps", "sweep_health") in jobs._SWEEPS
        assert ("social.sweeps", "sweep_analytics") in jobs._SWEEPS

    def test_the_sweeps_survive_being_run_by_the_tick(self, manager):
        """`run_sweeps` must not raise; a failing sweep is logged and skipped."""
        social.register()
        published_target(manager, destination(account()))
        assert jobs.run_sweeps() == []
