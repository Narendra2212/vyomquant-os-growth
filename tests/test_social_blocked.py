"""A destination held back by a rule, told apart from one a platform rejected.

THE PROPERTY THIS FILE PROTECTS.

`social.pre_publish_block` refuses for reasons that are decisions, not faults: the destination
was never confirmed as somewhere this organisation may post, the bot has no permission in that
channel, a community's minimum gap between promotional posts has not elapsed, promotional
clearance was never given. Those all used to land in `failed`, beside "the token expired" and
"Telegram returned 400".

The cost of that conflation falls on an operator. `failed` invites a retry, and retrying any of
the reasons above reproduces the refusal forever, because nothing about the platform is wrong.
`blocked` says a person has to act, and names which decision.

So the assertions here are about the *distinction* rather than about either state on its own: a
rule refusal is `blocked` and an API refusal is `failed`; a blocked destination is never counted
as published; an item with one published and one blocked reads as partially published rather than
complete or preparing; and a retry still works, because confirming a destination is exactly what
clears it.

No platform is contacted. `connectors._json_request` is replaced throughout, and the assertions
that matter check that it was **not** called at all.
"""
import json
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, connectors, crypto, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import telegram as tg  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw")
BOT = "123456:AAHfake-token-for-tests-only"


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_content_item_assets, social_clicks, social_post_metrics,
          social_account_health, social_platform_post_data, social_approvals,
          social_platform_targets, social_destinations, social_content_items, social_accounts,
          media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)
    social.register()
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


@pytest.fixture
def manager():
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES ('mgr@vyomquant.in','mgr','manager',1,'x')
                 RETURNING id, email, name, role, org_id""")
    auth.CURRENT_USER.set(row)
    return row


def account():
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, token_ciphertext)
                  VALUES (1,'telegram','vq-bot','VQ Bot',%s) RETURNING *""",
               (crypto.encrypt(BOT),))


def destination(acct, chat="@vyomquant", *, confirmed=True, status="active"):
    """A Telegram destination. `confirmed=False` is the gate this file exercises most."""
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="telegram",
        external_destination_id=chat, destination_name="VQ channel",
        connection_mode="bot", destination_type="channel")
    q("UPDATE social_destinations SET status = %s WHERE id = %s", (status, dest["id"]))
    if confirmed:
        social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def approved_target(manager, dest, body=CLEAN):
    item = publishing.create_item(org_id=1, creator=manager, title="Launch", body=body,
                                  platforms=["telegram"])
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'approved', body = %s
          WHERE item_id = %s""",
      (dest["id"], dest["social_account_id"], body, item["id"]))
    return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))


class Api:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", data=None, headers=None, timeout=30,
                 platform="platform"):
        self.calls.append(url)
        reply = self.replies.pop(0) if self.replies else {"ok": True,
                                                          "result": {"message_id": 1}}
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
# the distinction itself
# =============================================================================================
class TestTheDistinction:
    def test_an_unconfirmed_destination_is_blocked_not_failed(self, manager, api):
        """Nobody said this organisation may post there. Retrying cannot establish that."""
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        fake = api()

        result = publishing.publish_target(target["id"])

        assert "blocked" in result
        row = one("SELECT status, last_error FROM social_platform_targets WHERE id = %s",
                  (target["id"],))
        assert row["status"] == "blocked"
        assert row["last_error"]
        # And nothing was sent, which is the point of a gate that runs before the transport.
        assert fake.calls == []

    def test_a_platform_refusal_is_still_failed(self, manager, api):
        """The other half of the distinction, and it takes the *raising* path.

        A Telegram error arrives as `ConnectorError`, which `publish_target` records as `failed`
        and then re-raises so `jobs.fail` can schedule a backoff. That asymmetry is the design:
        a transport fault is worth another attempt, which is exactly why a rule refusal must not
        travel the same way -- it returns a value instead, and never retries.
        """
        dest = destination(account())
        target = approved_target(manager, dest)
        api({"ok": False, "description": "Bad Request: chat not found"})

        with pytest.raises(connectors.ConnectorError):
            publishing.publish_target(target["id"])

        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["status"] == "failed"

    def test_a_rule_refusal_does_not_raise_so_the_job_does_not_retry(self, manager, api):
        """The companion assertion. `publish_target` returning rather than raising is what keeps
        a blocked destination off the backoff schedule."""
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()

        result = publishing.publish_target(target["id"])      # no raise

        assert "blocked" in result

    def test_a_connector_that_cannot_confirm_is_failed_not_blocked(self, manager, api):
        """No post id and no `blocked` flag means the platform did not confirm. That is a
        fault, so it must not be filed as a decision waiting on a person."""
        dest = destination(account())
        target = approved_target(manager, dest)
        api({"ok": True, "result": {}})

        result = publishing.publish_target(target["id"])

        assert "failed" in result
        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["status"] == "failed"

    def test_blocked_is_recorded_in_the_decision_log(self, manager, api):
        """The log is append-only and is how "why did this not go out" is answered later."""
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()

        publishing.publish_target(target["id"])

        row = one("""SELECT decision, note FROM social_approvals
                      WHERE target_id = %s AND decision = 'blocked'""", (target["id"],))
        assert row is not None
        assert row["note"]

    def test_a_blocked_destination_is_never_counted_as_published(self, manager, api):
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()

        publishing.publish_target(target["id"])

        roll = publishing.rollup(target["item_id"])
        assert roll["published"] == 0
        assert roll["blocked"] == 1
        assert one("SELECT count(*) AS n FROM social_platform_post_data")["n"] == 0


# =============================================================================================
# the rollup, which is what the dashboard prints
# =============================================================================================
class TestRollup:
    def test_everything_blocked_reads_as_blocked_not_failed(self, manager, api):
        """Sending the operator to the retry button would be sending them to the one remedy
        that cannot work."""
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()
        publishing.publish_target(target["id"])

        assert publishing.rollup(target["item_id"])["state"] == "blocked"
        assert publishing.ROLLUP_LABEL["blocked"]

    def test_one_published_and_one_blocked_is_partially_published(self, manager, api):
        """The case that made this worth building: without `blocked` in the rollup, an item
        whose destinations were published and held fell through to `preparing`, which claimed a
        finished campaign had not started."""
        acct = account()
        good = destination(acct, chat="@vqnews")
        held = destination(acct, chat="@vqalgo", confirmed=False)

        # `destinations=`, not `platforms=["telegram","telegram"]`: the latter is deduplicated
        # through `dict.fromkeys` and yields one target, which is correct for that argument --
        # two copies of a platform is not two places. Two destinations on one platform is the
        # case here, and the destination list is how the composer expresses it.
        item = publishing.create_item(
            org_id=1, creator=manager, title="Launch", body=CLEAN, platforms=[],
            destinations=[{"destination_id": good["id"], "platform": "telegram",
                           "title": "Launch", "body": CLEAN},
                          {"destination_id": held["id"], "platform": "telegram",
                           "title": "Launch", "body": CLEAN}])
        targets = q("SELECT * FROM social_platform_targets WHERE item_id = %s ORDER BY id",
                    (item["id"],))
        assert len(targets) == 2
        q("""UPDATE social_platform_targets SET status = 'approved' WHERE item_id = %s""",
          (item["id"],))
        targets = q("SELECT * FROM social_platform_targets WHERE item_id = %s ORDER BY id",
                    (item["id"],))

        api({"ok": True, "result": {"message_id": 5}})
        publishing.publish_target(targets[0]["id"])
        publishing.publish_target(targets[1]["id"])

        roll = publishing.rollup(item["id"])
        assert roll["state"] == "partially_published"
        assert roll["published"] == 1
        assert roll["blocked"] == 1
        # And the item's own workflow status is finished rather than reset to the beginning.
        assert one("SELECT status FROM social_content_items WHERE id = %s",
                   (item["id"],))["status"] == "complete"

    def test_a_blocked_destination_does_not_leave_the_item_in_progress(self, manager, api):
        """Nothing will happen on its own, so showing the campaign as still working would
        misrepresent a wait with no end."""
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()
        publishing.publish_target(target["id"])

        assert publishing.rollup(target["item_id"])["state"] != "in_progress"
        assert publishing.rollup(target["item_id"])["outstanding"] == 0


# =============================================================================================
# retry, which must still work
# =============================================================================================
class TestRetry:
    def test_blocked_is_retryable_because_confirming_is_what_clears_it(self, manager, api):
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()
        publishing.publish_target(target["id"])
        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["status"] == "blocked"

        # The operator does the thing the block asked for.
        social.confirm_posting(dest["id"], 1, manager)
        q("""UPDATE social_platform_targets SET status = 'approved', last_error = NULL
              WHERE id = %s AND status = ANY(%s)""",
          (target["id"], sorted(publishing.RETRYABLE)))
        api({"ok": True, "result": {"message_id": 9}})

        result = publishing.publish_target(target["id"])

        assert result.get("published") == "telegram"
        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["status"] == "published"

    def test_blocked_is_in_the_retryable_set_and_published_is_not(self):
        assert "blocked" in publishing.RETRYABLE
        assert "failed" in publishing.RETRYABLE
        assert "published" not in publishing.RETRYABLE
        assert "cancelled" not in publishing.RETRYABLE

    def test_blocked_is_not_publishable_without_passing_the_gate_again(self, manager, api):
        """`PUBLISHABLE` is in the claiming UPDATE's WHERE clause. A blocked destination is not
        in it, so a stray job cannot publish one."""
        assert "blocked" not in publishing.PUBLISHABLE
        dest = destination(account(), confirmed=False)
        target = approved_target(manager, dest)
        api()
        publishing.publish_target(target["id"])

        fake = api({"ok": True, "result": {"message_id": 1}})
        again = publishing.publish_target(target["id"])

        assert "refused" in again
        assert fake.calls == []


# =============================================================================================
# the database accepts the word, in both places it has to
# =============================================================================================
class TestSchema:
    def test_the_target_status_check_admits_blocked(self, manager):
        dest = destination(account())
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET status = 'blocked' WHERE id = %s",
          (target["id"],))
        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (target["id"],))["status"] == "blocked"

    def test_the_decision_check_admits_blocked(self, manager):
        dest = destination(account())
        target = approved_target(manager, dest)
        q("""INSERT INTO social_approvals (org_id, item_id, target_id, decision, mode, note)
             VALUES (1,%s,%s,'blocked','system','a rule refused this')""",
          (target["item_id"], target["id"]))
        assert one("SELECT count(*) AS n FROM social_approvals WHERE decision = 'blocked'"
                   )["n"] == 1

    def test_an_invented_status_is_still_refused(self, manager):
        """The CHECK was widened, not removed."""
        import psycopg

        dest = destination(account())
        target = approved_target(manager, dest)
        with pytest.raises(psycopg.errors.CheckViolation):
            q("UPDATE social_platform_targets SET status = 'embargoed' WHERE id = %s",
              (target["id"],))
