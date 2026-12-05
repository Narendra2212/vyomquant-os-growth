"""The publishing calendar, and the reschedule that must leave no job behind.

The calendar itself is a read. The reschedule is not, and it is where the damage would be:
`sweep_due` enqueues `publish_target` as soon as `scheduled_at <= now()`, so a destination whose
time has passed may already have a *queued* job. Moving its time later without touching that job
publishes it at the old time anyway — requirement 13's "never leave old duplicate jobs scheduled
after a reschedule", which is a real sequence rather than a hypothetical one.

Four properties asserted hardest:

**A queued job is cancelled before the key is released.** Releasing first would let a concurrent
sweep enqueue a second job while the first was still queued.

**A running publish is refused, not rescheduled.** Cancelling the row would not recall the request
and moving the time would invite a second publication once the key was released.

**Only a dated destination is on the calendar.** A target still being prepared has no time, and
placing it on today would invent a schedule nobody set.

**Rescheduling needs `manager`.** It moves when something publishes, which is the same authority
as scheduling it in the first place.
"""
import os
import secrets
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, jobs, main, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")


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
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tg")
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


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


def account(identity=""):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, identity_key)
                  VALUES (1,'telegram','bot','VQ Bot',%s) RETURNING *""", (identity,))


def destination(acct, external="@vq", name="Brand channel"):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="telegram",
        external_destination_id=external, destination_name=name, connection_mode="bot")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def target(manager, dest, *, status="scheduled", when=None, published=None, title="Launch"):
    """A target with a time, which is what puts it on the calendar."""
    item = publishing.create_item(org_id=1, creator=manager, title=title, body=CLEAN,
                                  platforms=[],
                                  destinations=[{"destination_id": dest["id"],
                                                 "platform": "telegram"}])
    row = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    q("""UPDATE social_platform_targets
            SET status = %s, scheduled_at = %s, published_at = %s, account_id = %s
          WHERE id = %s""",
      (status, when, published, dest["social_account_id"], row["id"]))
    return one("SELECT * FROM social_platform_targets WHERE id = %s", (row["id"],))


def soon(hours=4):
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def past(hours=2):
    return datetime.now(timezone.utc) - timedelta(hours=hours)


# =============================================================================================
# the view
# =============================================================================================

class TestCalendarView:
    def test_a_scheduled_destination_appears(self, manager):
        target(manager, destination(account()), when=soon(2))
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "Launch" in page
        assert "Brand channel" in page

    def test_a_published_destination_appears_at_its_publication_time(self, manager):
        target(manager, destination(account()), status="published", published=past(3),
               title="Shipped")
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "Shipped" in page
        assert "Published" in page

    def test_an_undated_destination_is_absent(self, manager):
        """Placing it on today would invent a schedule nobody set."""
        target(manager, destination(account()), status="draft", when=None, title="Undated")
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "Undated" not in page

    def test_the_timezone_in_use_is_named(self, manager):
        page = client_for(manager).get("/admin/social/calendar").text
        assert publishing.TZ in page

    def test_a_destination_outside_the_window_is_absent(self, manager):
        target(manager, destination(account()), when=soon(24 * 90), title="FarFuture")
        page = client_for(manager).get("/admin/social/calendar?view=day").text
        assert "FarFuture" not in page

    @pytest.mark.parametrize("view", ["day", "week", "month"])
    def test_every_view_renders(self, manager, view):
        target(manager, destination(account()), when=soon(1))
        assert client_for(manager).get(
            f"/admin/social/calendar?view={view}").status_code == 200

    def test_an_unknown_view_falls_back_to_week(self, manager):
        assert client_for(manager).get(
            "/admin/social/calendar?view=decade").status_code == 200

    def test_a_malformed_start_date_falls_back_to_today(self, manager):
        assert client_for(manager).get(
            "/admin/social/calendar?start=not-a-date").status_code == 200

    def test_a_failed_destination_shows_its_error(self, manager):
        t = target(manager, destination(account()), status="failed", when=past(1))
        q("UPDATE social_platform_targets SET last_error = %s WHERE id = %s",
          ("Telegram refused: chat not found", t["id"]))
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "chat not found" in page

    def test_a_published_url_is_linked(self, manager):
        t = target(manager, destination(account()), status="published", published=past(1))
        q("UPDATE social_platform_targets SET external_url = %s WHERE id = %s",
          ("https://t.me/vq/42", t["id"]))
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "https://t.me/vq/42" in page

    def test_the_marketing_identity_is_shown(self, manager):
        target(manager, destination(account(identity="vyomquant_algo")), when=soon(1))
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "vyomquant_algo" in page


class TestCalendarFilters:
    def test_filtering_by_platform(self, manager):
        target(manager, destination(account()), when=soon(1), title="TelegramPost")
        page = client_for(manager).get(
            "/admin/social/calendar?view=week&platform=discord").text
        assert "TelegramPost" not in page

    def test_filtering_by_destination(self, manager):
        acct = account()
        first = destination(acct, external="@a", name="Brand")
        second = destination(acct, external="@b", name="Tech")
        target(manager, first, when=soon(1), title="BrandPost")
        target(manager, second, when=soon(1), title="TechPost")
        page = client_for(manager).get(
            f"/admin/social/calendar?view=week&destination={second['id']}").text
        assert "TechPost" in page
        assert "BrandPost" not in page

    def test_filtering_by_state(self, manager):
        dest = destination(account())
        target(manager, dest, when=soon(1), title="Pending")
        target(manager, dest, status="published", published=past(1), title="Gone")
        page = client_for(manager).get(
            "/admin/social/calendar?view=week&status=published").text
        assert "Gone" in page
        assert "Pending" not in page

    def test_filtering_by_campaign(self, manager):
        acct = account()
        keep = target(manager, destination(acct, external="@a", name="Brand"), when=soon(1),
                      title="Keep")
        target(manager, destination(acct, external="@b", name="Other"), when=soon(1),
               title="Drop")
        page = client_for(manager).get(
            f"/admin/social/calendar?view=week&item={keep['item_id']}").text
        assert "Keep" in page
        assert "Drop" not in page

    def test_another_organisations_destination_is_never_shown(self, manager):
        target(manager, destination(account()), when=soon(1), title="Ours")
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                          VALUES ('out@o.test','out','owner',%s,'x')
                          RETURNING id, email, name, role, org_id""", (other["id"],))
        page = client_for(outsider).get("/admin/social/calendar?view=week").text
        assert "Ours" not in page


class TestCalendarActions:
    def test_a_manager_is_offered_a_move_on_a_scheduled_destination(self, manager):
        target(manager, destination(account()), when=soon(1))
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "/admin/social/calendar/reschedule" in page

    def test_no_move_is_offered_on_a_published_destination(self, manager):
        """Offering it would suggest a publication can be un-sent."""
        target(manager, destination(account()), status="published", published=past(1))
        page = client_for(manager).get("/admin/social/calendar?view=week").text
        assert "/admin/social/calendar/reschedule" not in page

    def test_an_editor_is_not_offered_a_move(self, manager):
        target(manager, destination(account()), when=soon(1))
        editor = user("ed@vyomquant.in", "editor")
        page = client_for(editor).get("/admin/social/calendar?view=week").text
        assert "/admin/social/calendar/reschedule" not in page

    def test_a_viewer_can_read_the_calendar(self, manager):
        target(manager, destination(account()), when=soon(1))
        viewer = user("vw@vyomquant.in", "viewer")
        assert client_for(viewer).get("/admin/social/calendar").status_code == 200


# =============================================================================================
# reschedule
# =============================================================================================

class TestReschedule:
    def test_the_time_moves(self, manager):
        t = target(manager, destination(account()), when=soon(2))
        result = publishing.reschedule(t["id"], manager, when=soon(48))
        assert result["platform"] == "telegram"
        moved = one("SELECT scheduled_at, status FROM social_platform_targets WHERE id = %s",
                    (t["id"],))
        assert moved["status"] == "scheduled"
        assert moved["scheduled_at"] > soon(24)

    def test_an_approved_destination_can_be_given_a_time(self, manager):
        t = target(manager, destination(account()), status="approved", when=None)
        publishing.reschedule(t["id"], manager, when=soon(5))
        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (t["id"],))["status"] == "scheduled"

    def test_the_move_is_recorded_in_the_approval_trail(self, manager):
        t = target(manager, destination(account()), when=soon(2))
        publishing.reschedule(t["id"], manager, when=soon(48))
        row = one("""SELECT * FROM social_approvals WHERE target_id = %s AND decision = 'scheduled'
                      ORDER BY id DESC LIMIT 1""", (t["id"],))
        assert row is not None
        assert "Rescheduled from" in row["note"]
        assert row["actor_id"] == manager["id"]

    def test_it_is_audited(self, manager):
        t = target(manager, destination(account()), when=soon(2))
        publishing.reschedule(t["id"], manager, when=soon(48))
        assert one("SELECT 1 FROM audit_log WHERE action = 'publish_rescheduled'") is not None

    def test_a_queued_job_is_cancelled_so_the_old_time_cannot_fire(self, manager):
        """The sequence requirement 13 names: a due target already has a job waiting."""
        t = target(manager, destination(account()), when=past(1))
        publishing.sweep_due()
        job = one("SELECT id, status FROM jobs WHERE kind = 'publish_target'")
        assert job["status"] == "queued"

        result = publishing.reschedule(t["id"], manager, when=soon(48))
        assert result["jobs_cancelled"] == 1
        assert one("SELECT status FROM jobs WHERE id = %s", (job["id"],))["status"] == \
            "cancelled"

    def test_the_key_is_released_so_the_new_time_can_queue(self, manager):
        t = target(manager, destination(account()), when=past(1))
        publishing.sweep_due()
        publishing.reschedule(t["id"], manager, when=past(0))
        # Due again at the new time: the sweep must be able to queue a fresh job.
        publishing.sweep_due()
        statuses = sorted(r["status"] for r in
                          q("SELECT status FROM jobs WHERE kind = 'publish_target'"))
        assert statuses == ["cancelled", "queued"]

    def test_no_duplicate_job_is_left_queued(self, manager):
        t = target(manager, destination(account()), when=past(1))
        publishing.sweep_due()
        publishing.reschedule(t["id"], manager, when=past(0))
        publishing.sweep_due()
        queued = q("""SELECT id FROM jobs WHERE kind = 'publish_target' AND status = 'queued'""")
        assert len(queued) == 1

    def test_a_running_publish_is_refused(self, manager):
        """Cancelling the row would not recall the request already in flight."""
        t = target(manager, destination(account()), when=past(1))
        publishing.sweep_due()
        q("UPDATE jobs SET status = 'running' WHERE kind = 'publish_target'")
        with pytest.raises(HTTPException) as exc:
            publishing.reschedule(t["id"], manager, when=soon(48))
        assert exc.value.status_code == 409
        assert "already running" in exc.value.detail

    def test_a_running_publish_leaves_the_time_untouched(self, manager):
        t = target(manager, destination(account()), when=past(1))
        before = one("SELECT scheduled_at FROM social_platform_targets WHERE id = %s",
                     (t["id"],))["scheduled_at"]
        publishing.sweep_due()
        q("UPDATE jobs SET status = 'running' WHERE kind = 'publish_target'")
        with pytest.raises(HTTPException):
            publishing.reschedule(t["id"], manager, when=soon(48))
        assert one("SELECT scheduled_at FROM social_platform_targets WHERE id = %s",
                   (t["id"],))["scheduled_at"] == before

    def test_a_published_destination_cannot_be_rescheduled(self, manager):
        t = target(manager, destination(account()), status="published", published=past(1))
        with pytest.raises(HTTPException) as exc:
            publishing.reschedule(t["id"], manager, when=soon(5))
        assert exc.value.status_code == 400
        assert "nothing to reschedule" in exc.value.detail

    def test_a_cancelled_destination_cannot_be_rescheduled(self, manager):
        t = target(manager, destination(account()), status="cancelled", when=soon(1))
        with pytest.raises(HTTPException):
            publishing.reschedule(t["id"], manager, when=soon(5))

    def test_an_editor_cannot_reschedule(self, manager):
        t = target(manager, destination(account()), when=soon(1))
        editor = user("ed@vyomquant.in", "editor")
        with pytest.raises(HTTPException) as exc:
            publishing.reschedule(t["id"], editor, when=soon(5))
        assert exc.value.status_code == 403

    def test_another_organisations_destination_cannot_be_rescheduled(self, manager):
        t = target(manager, destination(account()), when=soon(1))
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                          VALUES ('out@o.test','out','owner',%s,'x')
                          RETURNING id, email, name, role, org_id""", (other["id"],))
        auth.CURRENT_USER.set(outsider)
        with pytest.raises(HTTPException) as exc:
            publishing.reschedule(t["id"], outsider, when=soon(5))
        assert exc.value.status_code == 404

    def test_a_missing_time_is_refused(self, manager):
        t = target(manager, destination(account()), when=soon(1))
        with pytest.raises(HTTPException) as exc:
            publishing.reschedule(t["id"], manager, when=None)
        assert exc.value.status_code == 400


class TestRescheduleRoute:
    def test_the_route_moves_the_time(self, manager):
        t = target(manager, destination(account()), when=soon(2))
        response = client_for(manager).post(
            "/admin/social/calendar/reschedule",
            data={"target": str(t["id"]), "when": "2027-06-01T09:00"},
            follow_redirects=False)
        assert response.status_code == 303
        assert one("SELECT scheduled_at FROM social_platform_targets WHERE id = %s",
                   (t["id"],))["scheduled_at"].year == 2027

    def test_the_route_reports_a_cancelled_job(self, manager):
        t = target(manager, destination(account()), when=past(1))
        publishing.sweep_due()
        response = client_for(manager).post(
            "/admin/social/calendar/reschedule",
            data={"target": str(t["id"]), "when": "2027-06-01T09:00"},
            follow_redirects=False)
        assert "cancelled" in response.headers["location"]

    def test_the_route_reports_a_refusal_rather_than_raising(self, manager):
        t = target(manager, destination(account()), status="published", published=past(1))
        response = client_for(manager).post(
            "/admin/social/calendar/reschedule",
            data={"target": str(t["id"]), "when": "2027-06-01T09:00"},
            follow_redirects=False)
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    def test_a_non_numeric_target_is_refused(self, manager):
        response = client_for(manager).post(
            "/admin/social/calendar/reschedule",
            data={"target": "abc", "when": "2027-06-01T09:00"}, follow_redirects=False)
        assert "error=" in response.headers["location"]

    def test_a_viewer_cannot_post_a_reschedule(self, manager):
        t = target(manager, destination(account()), when=soon(1))
        viewer = user("vw@vyomquant.in", "viewer")
        assert client_for(viewer).post(
            "/admin/social/calendar/reschedule",
            data={"target": str(t["id"]), "when": "2027-06-01T09:00"},
            follow_redirects=False).status_code == 403
