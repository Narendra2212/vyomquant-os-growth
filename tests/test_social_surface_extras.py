"""The analytics page and the marketing-identity editor.

The analytics page exists to render one distinction honestly, and that is what these tests are
mostly about: requirement 12.2 says an unavailable metric must never read as a zero, so every
figure is shown against its denominator — measured, unavailable, and not yet collected. A page
that printed "40 likes" without saying it came from two of ten posts would be inventing an
analytic.

The identity editor exists because `identity_key`, `audience`, `content_pillars`, `tone` and
`posting_days` have been columns since migration 023 and were reachable from nowhere a person
could use. The composer already reads `identity_key` for `utm_term`; this makes the rest real.
"""
import json
import os
import secrets
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, main, publishing, social, socialui  # noqa: E402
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
    monkeypatch.setenv("X_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("X_CLIENT_ID", "c")
    monkeypatch.setenv("X_CLIENT_SECRET", "c")
    monkeypatch.setenv("X_REFRESH_TOKEN", "r")
    monkeypatch.setenv("X_USD_PER_POST", "0.01")
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user(email="adm@vyomquant.in", role="admin", org_id=1):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
              (email, email.split("@")[0], role, org_id))
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def admin():
    return user()


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def account(platform="x", external_id="vq", identity=""):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, identity_key)
                  VALUES (1,%s,%s,'VQ Account',%s) RETURNING *""",
               (platform, external_id, identity))


def destination(acct, external="vq", name="Brand"):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform=acct["platform"],
        external_destination_id=external, destination_name=name,
        connection_mode="bot" if acct["platform"] == "telegram" else "api")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def published(admin, dest, *, title="Launch", hours=3, url=""):
    item = publishing.create_item(org_id=1, creator=admin, title=title, body=CLEAN,
                                  platforms=[],
                                  destinations=[{"destination_id": dest["id"],
                                                 "platform": dest["platform"]}])
    row = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    q("""UPDATE social_platform_targets
            SET status = 'published', published_at = now() - make_interval(hours => %s),
                account_id = %s, external_url = %s
          WHERE id = %s""", (hours, dest["social_account_id"], url, row["id"]))
    return one("SELECT * FROM social_platform_targets WHERE id = %s", (row["id"],))


def collected(target, *, available=True, values=None, reason="", hours_ago=1):
    q("""INSERT INTO social_post_metrics
           (org_id, target_id, platform, available, unavailable_reason, metrics, collected_at)
         VALUES (1,%s,%s,%s,%s,%s, now() - make_interval(hours => %s))""",
      (target["id"], target["platform"], available, reason,
       json.dumps(values or {}), hours_ago))


# =============================================================================================
# the analytics page
# =============================================================================================

class TestAnalyticsPage:
    def test_it_renders_with_nothing_published(self, admin):
        page = client_for(admin).get("/admin/social/analytics").text
        assert "Nothing has been published" in page

    def test_an_available_figure_is_shown(self, admin):
        t = published(admin, destination(account()))
        collected(t, values={"like_count": 12, "impression_count": 400})
        page = client_for(admin).get("/admin/social/analytics").text
        assert "like count" in page
        assert "12" in page and "400" in page

    def test_an_available_zero_is_shown_as_a_number(self, admin):
        """Distinct from unavailable: the platform said nobody liked it."""
        t = published(admin, destination(account()))
        collected(t, values={"like_count": 0})
        page = client_for(admin).get("/admin/social/analytics").text
        assert "like count" in page
        assert "unavailable" not in page.split("Published destinations")[1]

    def test_an_unavailable_metric_shows_the_platforms_reason(self, admin):
        t = published(admin, destination(account()))
        collected(t, available=False,
                  reason="X does not expose impressions on the current access tier.")
        page = client_for(admin).get("/admin/social/analytics").text
        assert "unavailable" in page
        assert "current access tier" in page

    def test_an_uncollected_post_says_so_rather_than_showing_zero(self, admin):
        """The third state: nobody has looked yet."""
        published(admin, destination(account()))
        page = client_for(admin).get("/admin/social/analytics").text
        assert "not yet collected" in page

    def test_the_denominator_is_always_shown(self, admin):
        acct = account()
        dest = destination(acct)
        a = published(admin, dest, title="One")
        collected(a, values={"like_count": 40})
        published(admin, destination(acct, external="vq2", name="Second"), title="Two")
        page = client_for(admin).get("/admin/social/analytics").text
        assert "1 measured" in page
        assert "1 not yet collected" in page

    def test_a_platform_with_no_metrics_route_is_explained(self, admin):
        """Telegram's Bot API exposes no view or reaction count for a past message."""
        acct = account(platform="telegram", external_id="@vq")
        t = published(admin, destination(acct, external="@vq"))
        collected(t, available=False, reason="Telegram exposes no engagement metrics.")
        page = client_for(admin).get("/admin/social/analytics").text
        assert "exposes no engagement metrics" in page
        assert "That is the platform, not a collection failure" in page

    def test_figures_are_not_summed_across_platforms(self, admin):
        """Reddit score and X impressions are different units; one total would mean nothing."""
        x_target = published(admin, destination(account()), title="XPost")
        collected(x_target, values={"like_count": 5})
        tg = account(platform="telegram", external_id="@vq")
        tg_target = published(admin, destination(tg, external="@vq"), title="TgPost")
        collected(tg_target, values={"views": 100})
        page = client_for(admin).get("/admin/social/analytics").text
        # Each platform gets its own card with its own vocabulary.
        assert page.count("measured") >= 2
        assert "like count" in page and "views" in page

    def test_the_warning_about_empty_columns_is_present(self, admin):
        assert "An empty column is not a zero" in \
            client_for(admin).get("/admin/social/analytics").text

    def test_filtering_by_platform(self, admin):
        published(admin, destination(account()), title="XOnly")
        page = client_for(admin).get("/admin/social/analytics?platform=telegram").text
        assert "XOnly" not in page

    def test_the_window_is_bounded(self, admin):
        published(admin, destination(account()), title="Ancient", hours=24 * 200)
        page = client_for(admin).get("/admin/social/analytics?days=30").text
        assert "Ancient" not in page

    def test_an_absurd_window_is_clamped(self, admin):
        assert client_for(admin).get(
            "/admin/social/analytics?days=99999").status_code == 200

    def test_a_published_url_is_linked(self, admin):
        published(admin, destination(account()), url="https://x.com/i/web/status/1")
        page = client_for(admin).get("/admin/social/analytics").text
        assert "https://x.com/i/web/status/1" in page

    def test_a_tracked_link_is_flagged(self, admin):
        t = published(admin, destination(account()))
        social.set_tracked_url(t["id"], 1, "https://vyomquant.in/x?utm_source=x")
        page = client_for(admin).get("/admin/social/analytics").text
        assert "utm" in page

    def test_the_outstanding_funnel_join_is_stated(self, admin):
        """Honesty about what is not there yet.

        The boundary moved when `social_clicks` was added: the click itself is now counted, so
        the page no longer says clicks are missing. What is still unjoined is everything *after*
        the click, and that is what has to be stated -- a page claiming a conversion it never
        measured is the thing this test exists to prevent.
        """
        page = client_for(admin).get("/admin/social/analytics").text
        assert "registrations, trials and paid subscriptions" in page
        assert "attributions" in page

    def test_another_organisations_posts_are_never_shown(self, admin):
        published(admin, destination(account()), title="Ours")
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = user("out@o.test", "owner", org_id=other["id"])
        page = client_for(outsider).get("/admin/social/analytics").text
        assert "Ours" not in page

    def test_a_viewer_can_read_it(self, admin):
        published(admin, destination(account()))
        viewer = user("vw@vyomquant.in", "viewer")
        assert client_for(viewer).get("/admin/social/analytics").status_code == 200


class TestMetricTotals:
    def test_the_three_states_are_counted_separately(self, admin):
        acct = account()
        dest = destination(acct)
        a = published(admin, dest, title="A")
        collected(a, values={"likes": 3})
        b = published(admin, destination(acct, external="b", name="B"), title="B")
        collected(b, available=False, reason="no access")
        published(admin, destination(acct, external="c", name="C"), title="C")

        rows = social.published_with_metrics(1)
        totals = social.metric_totals(rows)["x"]
        assert totals["measured"] == 1
        assert totals["unavailable"] == 1
        assert totals["unlooked"] == 1

    def test_values_are_summed_only_across_measured_rows(self, admin):
        acct = account()
        dest = destination(acct)
        a = published(admin, dest, title="A")
        collected(a, values={"likes": 3})
        b = published(admin, destination(acct, external="b", name="B"), title="B")
        collected(b, values={"likes": 4})
        c = published(admin, destination(acct, external="c", name="C"), title="C")
        collected(c, available=False, reason="no access")

        totals = social.metric_totals(social.published_with_metrics(1))["x"]
        assert totals["values"]["likes"] == 7
        assert totals["measured"] == 2

    def test_only_the_latest_collection_counts(self, admin):
        t = published(admin, destination(account()))
        collected(t, values={"likes": 1}, hours_ago=5)
        collected(t, values={"likes": 9}, hours_ago=1)
        totals = social.metric_totals(social.published_with_metrics(1))["x"]
        assert totals["values"]["likes"] == 9
        assert totals["measured"] == 1

    def test_an_unpublished_target_is_absent(self, admin):
        dest = destination(account())
        publishing.create_item(org_id=1, creator=admin, title="Draft", body=CLEAN,
                               platforms=[],
                               destinations=[{"destination_id": dest["id"], "platform": "x"}])
        assert social.published_with_metrics(1) == []


# =============================================================================================
# the marketing identity editor
# =============================================================================================

class TestIdentityPage:
    def test_it_renders_the_account(self, admin):
        acct = account(identity="vyomquant_algo")
        page = client_for(admin).get(f"/admin/social/accounts/{acct['id']}").text
        assert "VQ Account" in page
        assert "vyomquant_algo" in page

    def test_it_offers_the_fixed_pillar_vocabulary(self, admin):
        """Free text would produce 'Education', 'educational' and 'edu' in three rows."""
        acct = account()
        page = client_for(admin).get(f"/admin/social/accounts/{acct['id']}").text
        for pillar in socialui.PILLARS:
            assert pillar in page

    def test_it_lists_the_accounts_destinations(self, admin):
        acct = account()
        destination(acct, name="Brand channel")
        page = client_for(admin).get(f"/admin/social/accounts/{acct['id']}").text
        assert "Brand channel" in page

    def test_it_shows_the_health_history(self, admin):
        acct = account()
        q("""INSERT INTO social_account_health (org_id, account_id, health_status, detail)
             VALUES (1,%s,'degraded','bot lost Post Messages')""", (acct["id"],))
        page = client_for(admin).get(f"/admin/social/accounts/{acct['id']}").text
        assert "degraded" in page
        assert "Post Messages" in page

    def test_an_account_with_no_check_says_so(self, admin):
        acct = account()
        page = client_for(admin).get(f"/admin/social/accounts/{acct['id']}").text
        assert "No check recorded yet" in page

    def test_the_accounts_list_links_to_it(self, admin):
        acct = account()
        page = client_for(admin).get("/admin/social/accounts").text
        assert f"/admin/social/accounts/{acct['id']}" in page

    def test_another_organisations_account_is_not_readable(self, admin):
        acct = account()
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = user("out@o.test", "owner", org_id=other["id"])
        assert client_for(outsider).get(
            f"/admin/social/accounts/{acct['id']}").status_code == 404

    def test_a_viewer_can_read_the_positioning(self, admin):
        """Positioning nobody can see is positioning nobody follows."""
        acct = account()
        viewer = user("vw@vyomquant.in", "viewer")
        assert client_for(viewer).get(
            f"/admin/social/accounts/{acct['id']}").status_code == 200


class TestIdentitySave:
    def test_it_stores_every_field(self, admin):
        acct = account()
        response = client_for(admin).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"identity_key": "vyomquant_tech", "audience": "Backend engineers",
                  "tone": "Technical", "pillar": ["engineering", "education"],
                  "day": ["2", "4"]},
            follow_redirects=False)
        assert response.status_code == 303
        row = one("SELECT * FROM social_accounts WHERE id = %s", (acct["id"],))
        assert row["identity_key"] == "vyomquant_tech"
        assert row["audience"] == "Backend engineers"
        assert row["tone"] == "Technical"
        assert set(row["content_pillars"]) == {"engineering", "education"}
        assert row["posting_days"] == [2, 4]

    def test_an_unknown_pillar_is_dropped(self, admin):
        acct = account()
        client_for(admin).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"pillar": ["engineering", "astrology"]}, follow_redirects=False)
        assert one("SELECT content_pillars FROM social_accounts WHERE id = %s",
                   (acct["id"],))["content_pillars"] == ["engineering"]

    def test_an_out_of_range_day_is_dropped(self, admin):
        acct = account()
        client_for(admin).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"day": ["0", "3", "9", "x"]}, follow_redirects=False)
        assert one("SELECT posting_days FROM social_accounts WHERE id = %s",
                   (acct["id"],))["posting_days"] == [3]

    def test_days_are_stored_in_order_without_duplicates(self, admin):
        acct = account()
        client_for(admin).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"day": ["5", "1", "5", "3"]}, follow_redirects=False)
        assert one("SELECT posting_days FROM social_accounts WHERE id = %s",
                   (acct["id"],))["posting_days"] == [1, 3, 5]

    def test_the_identity_key_reaches_attribution(self, admin):
        """The whole reason the field exists: comparing the three identities."""
        acct = account()
        client_for(admin).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"identity_key": "vyomquant_algo"}, follow_redirects=False)
        dest = destination(acct)
        target = published(admin, dest)
        url = social.utm_url("https://vyomquant.in/start", target, dest,
                             one("SELECT identity_key FROM social_accounts WHERE id = %s",
                                 (acct["id"],)))
        assert "utm_term=vyomquant-algo" in url

    def test_a_manager_cannot_edit_the_identity(self, admin):
        """This row is what every credential hangs off, so editing is `admin`."""
        acct = account()
        manager = user("mgr@vyomquant.in", "manager")
        assert client_for(manager).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"identity_key": "x"}, follow_redirects=False).status_code == 403

    def test_another_organisations_account_cannot_be_edited(self, admin):
        acct = account()
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        outsider = user("out@o.test", "admin", org_id=other["id"])
        assert client_for(outsider).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"identity_key": "theirs"}, follow_redirects=False).status_code == 404
        assert one("SELECT identity_key FROM social_accounts WHERE id = %s",
                   (acct["id"],))["identity_key"] == ""

    def test_the_save_is_audited(self, admin):
        acct = account()
        client_for(admin).post(
            f"/admin/social/accounts/{acct['id']}/identity",
            data={"pillar": ["product"]}, follow_redirects=False)
        assert one("SELECT 1 FROM audit_log WHERE action = 'social_identity_saved'") is not None
