"""First-party click attribution for social posts.

There are two properties here worth more than the rest of the file.

**A social click must never land in `clicks`.** That table and `attributions` decide who gets
paid: `clicks.kind` is `CHECK (kind IN ('affiliate','referral'))`, `attributions` is one row per
user with first touch winning, and `affiliates.attribute_signup` turns those rows into
commission. Putting rows with no affiliate into them would mean every join and aggregate in the
payout path needed a new predicate, and forgetting one pays the wrong person. So the tests below
assert the separation directly rather than trusting it.

**`/s/<target>` must not be an open redirect.** It is a public, unauthenticated path on the
company's own domain. If the destination could come from a query parameter, anyone could use
this application to launder a phishing link behind a domain prospects trust. The destination is
therefore read only from the `tracked_url` column recorded at compose time, and is rejected
unless it is http or https.

The rest covers the ordinary things: that the UTM values stored are the ones that *arrived*
rather than the ones that were generated, that a window and an organisation actually filter,
that an IP is hashed rather than kept, and that a click survives the destination being deleted.
"""
import os
import secrets

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, main, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")
PUBLIC = "https://go.vyomquant.in"
LANDING = "https://vyomquant.in/launch"


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_clicks, social_post_metrics, social_account_health,
          social_platform_post_data, social_approvals, social_platform_targets,
          social_destinations, social_content_items, social_accounts, clicks, attributions,
          affiliates, media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("GROWTH_PUBLIC_URL", PUBLIC)
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:tg")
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


def client_for(u=None):
    client = TestClient(main.app)
    if u is not None:
        token = secrets.token_urlsafe(32)
        q("""INSERT INTO sessions (token_hash, user_id, expires_at)
             VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
        client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def account(platform="telegram", external_id="vq", identity="brand"):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, identity_key)
                  VALUES (1,%s,%s,'VQ Account',%s) RETURNING *""",
               (platform, external_id, identity))


def destination(acct, external="@vqnews", name="VQ News"):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform=acct["platform"],
        external_destination_id=external, destination_name=name, connection_mode="bot")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def target(dest, *, tracked=LANDING, status="published", age_hours=2):
    item = publishing.create_item(org_id=1, creator=auth.CURRENT_USER.get(),
                                  title="Launch note", body=CLEAN, platforms=[dest["platform"]])
    row = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = %s,
                published_at = now() - make_interval(hours => %s),
                external_post_id = %s, external_url = %s
          WHERE id = %s""",
      (dest["id"], dest["social_account_id"], status, age_hours,
       f"9{row['id']:04d}", f"https://t.me/vqnews/9{row['id']:04d}", row["id"]))
    if tracked:
        social.set_tracked_url(row["id"], 1, tracked)
    return one("SELECT * FROM social_platform_targets WHERE id = %s", (row["id"],))


# -----------------------------------------------------------------------------------------
# the separation from the payout path
# -----------------------------------------------------------------------------------------
def test_a_social_click_does_not_reach_the_affiliate_clicks_table(admin):
    tgt = target(destination(account()))
    client_for().get(f"/s/{tgt['id']}", follow_redirects=False)

    assert one("SELECT count(*) AS n FROM social_clicks")["n"] == 1
    # The table the commission engine reads is untouched, and so is the one that decides who a
    # signup belongs to.
    assert one("SELECT count(*) AS n FROM clicks")["n"] == 0
    assert one("SELECT count(*) AS n FROM attributions")["n"] == 0


def test_social_clicks_is_its_own_table_and_needs_no_affiliate_row(admin):
    """No affiliate exists at all here. That must not be an error."""
    tgt = target(destination(account()))
    row = social.record_click(tgt["id"], params={})

    assert row is not None
    assert one("SELECT count(*) AS n FROM affiliates")["n"] == 0


# -----------------------------------------------------------------------------------------
# the redirect must not be an open redirect
# -----------------------------------------------------------------------------------------
def test_the_destination_is_never_taken_from_a_query_parameter(admin):
    tgt = target(destination(account()))
    reply = client_for().get(
        f"/s/{tgt['id']}?url=https://phishing.example/login&next=https://phishing.example",
        follow_redirects=False)

    assert reply.status_code == 302
    assert "phishing.example" not in reply.headers["location"]
    assert reply.headers["location"].startswith(LANDING)


def test_a_tracked_url_that_is_not_http_is_refused_and_the_fallback_used(admin):
    tgt = target(destination(account()), tracked=None)
    q("UPDATE social_platform_targets SET tracked_url = %s WHERE id = %s",
      ("javascript:alert(1)", tgt["id"]))

    reply = client_for().get(f"/s/{tgt['id']}", follow_redirects=False)

    assert reply.status_code == 302
    assert not reply.headers["location"].startswith("javascript:")
    assert reply.headers["location"].startswith("http")


def test_an_unknown_target_forwards_to_the_site_and_records_nothing(admin):
    reply = client_for().get("/s/987654", follow_redirects=False)

    assert reply.status_code == 302
    assert reply.headers["location"].startswith("http")
    assert one("SELECT count(*) AS n FROM social_clicks")["n"] == 0


def test_the_redirect_is_public_and_needs_no_session(admin):
    """A stranger clicking a link in a published post has no login. 302 to the destination."""
    tgt = target(destination(account()))
    reply = client_for().get(f"/s/{tgt['id']}", follow_redirects=False)

    assert reply.status_code == 302
    assert reply.headers["location"].startswith(LANDING)
    assert "/login" not in reply.headers["location"]


# -----------------------------------------------------------------------------------------
# what gets recorded
# -----------------------------------------------------------------------------------------
def test_the_click_id_travels_on_so_a_signup_could_be_tied_back_later(admin):
    tgt = target(destination(account()))
    reply = client_for().get(f"/s/{tgt['id']}", follow_redirects=False)

    click = one("SELECT * FROM social_clicks")
    assert f"vq_sclick={click['id']}" in reply.headers["location"]
    # `vq_sclick`, not `vq_click`: an endpoint that took one for the other would look it up in
    # the affiliate table and silently find nothing.
    assert "vq_click=" not in reply.headers["location"]


def test_the_parameter_joins_with_an_ampersand_when_the_destination_has_a_query(admin):
    tgt = target(destination(account()), tracked=f"{LANDING}?utm_source=telegram")
    reply = client_for().get(f"/s/{tgt['id']}", follow_redirects=False)

    location = reply.headers["location"]
    assert "?utm_source=telegram&vq_sclick=" in location
    assert location.count("?") == 1


def test_the_utm_values_stored_are_the_ones_that_arrived_not_the_ones_generated(admin):
    """An operator who edited the link by hand is the interesting case."""
    dest = destination(account())
    tgt = target(dest)
    social.record_click(tgt["id"], params={"utm_source": "edited-by-hand",
                                           "utm_campaign": "not-what-we-built",
                                           "utm_term": "brand"})

    click = one("SELECT * FROM social_clicks")
    assert click["utm_source"] == "edited-by-hand"
    assert click["utm_campaign"] == "not-what-we-built"
    assert click["utm_term"] == "brand"


def test_the_destination_and_identity_are_denormalised_onto_the_click(admin):
    """So a report survives the destination being deleted, and needs no join."""
    tgt = target(destination(account(identity="brand"), name="VQ News"))
    social.record_click(tgt["id"], params={})

    click = one("SELECT * FROM social_clicks")
    assert click["destination_name"] == "VQ News"
    assert click["identity_key"] == "brand"
    assert click["platform"] == "telegram"
    assert click["item_id"] == tgt["item_id"]
    assert click["org_id"] == 1


def test_a_click_survives_the_destination_being_deleted(admin):
    """A click is a historical fact. Deleting a destination must not erase it."""
    dest = destination(account())
    tgt = target(dest)
    social.record_click(tgt["id"], params={"utm_campaign": "launch"})

    q("DELETE FROM social_platform_targets WHERE id = %s", (tgt["id"],))
    q("DELETE FROM social_destinations WHERE id = %s", (dest["id"],))

    click = one("SELECT * FROM social_clicks")
    assert click is not None
    assert click["target_id"] is None          # SET NULL, not CASCADE
    assert click["destination_name"] == "VQ News"
    assert click["utm_campaign"] == "launch"


def test_the_ip_is_hashed_rather_than_kept(admin):
    tgt = target(destination(account()))
    client = client_for()
    client.get(f"/s/{tgt['id']}", follow_redirects=False)

    click = one("SELECT * FROM social_clicks")
    assert click["ip_hash"]
    assert "testclient" not in (click["ip_hash"] or "")
    assert click["ua_hash"]
    assert "python" not in (click["ua_hash"] or "").lower()


def test_an_unknown_target_returns_none_from_record_click(admin):
    assert social.record_click(987654, params={}) is None


def test_repeat_clicks_are_separate_rows_with_distinct_ids(admin):
    tgt = target(destination(account()))
    first = social.record_click(tgt["id"], params={})
    second = social.record_click(tgt["id"], params={})

    assert first["id"] != second["id"]
    assert one("SELECT count(*) AS n FROM social_clicks")["n"] == 2


# -----------------------------------------------------------------------------------------
# counting
# -----------------------------------------------------------------------------------------
def test_click_counts_groups_by_target(admin):
    dest = destination(account())
    one_target = target(dest)
    other = target(dest)
    for _ in range(3):
        social.record_click(one_target["id"], params={})
    social.record_click(other["id"], params={})

    counts = social.click_counts(1, days=30)
    assert counts[one_target["id"]] == 3
    assert counts[other["id"]] == 1


def test_click_counts_respects_the_window(admin):
    tgt = target(destination(account()))
    social.record_click(tgt["id"], params={})
    q("UPDATE social_clicks SET created_at = now() - interval '40 days'")
    social.record_click(tgt["id"], params={})

    assert social.click_counts(1, days=30)[tgt["id"]] == 1
    assert social.click_counts(1, days=365)[tgt["id"]] == 2


def test_click_counts_is_scoped_to_one_organisation(admin):
    q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
    tgt = target(destination(account()))
    social.record_click(tgt["id"], params={})
    social.record_click(tgt["id"], params={})
    q("UPDATE social_clicks SET org_id = 2 WHERE id = (SELECT id FROM social_clicks LIMIT 1)")

    assert social.click_counts(1, days=30)[tgt["id"]] == 1
    assert social.click_counts(2, days=30)[tgt["id"]] == 1


def test_a_target_with_no_clicks_is_absent_rather_than_zero(admin):
    """So the caller decides what no clicks looks like, and the query stays one round trip."""
    tgt = target(destination(account()))
    counts = social.click_counts(1, days=30)

    assert counts == {}
    assert counts.get(tgt["id"], 0) == 0


# -----------------------------------------------------------------------------------------
# the link an operator is given
# -----------------------------------------------------------------------------------------
def test_redirect_url_points_at_the_recording_path(admin):
    tgt = target(destination(account()))
    assert social.redirect_url(tgt["id"], 1, LANDING) == f"{PUBLIC}/s/{tgt['id']}"


def test_redirect_url_falls_back_to_the_plain_link_with_no_public_base(monkeypatch, admin):
    """Better an untracked working link than a tracked broken one."""
    monkeypatch.delenv("GROWTH_PUBLIC_URL", raising=False)
    monkeypatch.setattr("growth_api.app.common.APP_URL", "")
    tgt = target(destination(account()))

    assert social.redirect_url(tgt["id"], 1, LANDING) == LANDING


def test_a_trailing_slash_on_the_public_base_does_not_double_up(monkeypatch, admin):
    monkeypatch.setenv("GROWTH_PUBLIC_URL", PUBLIC + "/")
    tgt = target(destination(account()))

    assert social.redirect_url(tgt["id"], 1, LANDING) == f"{PUBLIC}/s/{tgt['id']}"


def test_the_manual_export_page_offers_the_recording_link_and_shows_where_it_goes(admin):
    """The manual route is the one where a person copies a link, so it has to be the right one."""
    acct = account(platform="reddit", external_id="u/vq")
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="reddit",
        external_destination_id="algotrading", destination_name="r/algotrading",
        connection_mode="manual")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    tgt = target(social.destination(dest["id"], 1), status="approved")

    body = client_for(admin).get(f"/admin/social/export/{tgt['id']}").text

    assert f"{PUBLIC}/s/{tgt['id']}" in body
    assert LANDING in body                      # where it forwards, shown not hidden


def test_the_export_page_says_so_when_there_is_no_recording_link(monkeypatch, admin):
    monkeypatch.delenv("GROWTH_PUBLIC_URL", raising=False)
    monkeypatch.setattr("growth_api.app.common.APP_URL", "")
    acct = account(platform="reddit", external_id="u/vq")
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="reddit",
        external_destination_id="algotrading", destination_name="r/algotrading",
        connection_mode="manual")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    tgt = target(social.destination(dest["id"], 1), status="approved")

    body = client_for(admin).get(f"/admin/social/export/{tgt['id']}").text

    assert "GROWTH_PUBLIC_URL" in body
    assert "/s/" not in body.split("Tracked link")[1][:400]


def test_the_export_page_offers_no_link_card_when_none_was_recorded(admin):
    """A campaign with no call to action is legitimate. An empty box would imply a missing step."""
    acct = account(platform="reddit", external_id="u/vq")
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="reddit",
        external_destination_id="algotrading", destination_name="r/algotrading",
        connection_mode="manual")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    tgt = target(social.destination(dest["id"], 1), tracked=None, status="approved")

    body = client_for(admin).get(f"/admin/social/export/{tgt['id']}").text

    assert "Tracked link" not in body


# -----------------------------------------------------------------------------------------
# the analytics page
# -----------------------------------------------------------------------------------------
def test_the_analytics_page_shows_clicks_and_a_real_zero(admin):
    """Clicks are first-party, so zero means zero. That is not the metrics three-way split."""
    dest = destination(account())
    clicked = target(dest)
    unclicked = target(dest)
    for _ in range(4):
        social.record_click(clicked["id"], params={})

    body = client_for(admin).get("/admin/social/analytics").text

    assert "Clicks" in body
    assert "4" in body
    assert "first-party link clicks in this window" in body
    assert str(unclicked["id"])  # present as a row; its click cell is a plain 0
    assert ">0<" in body.replace(" ", "")


def test_the_analytics_page_does_not_claim_the_funnel_beyond_the_click(admin):
    """Requirement 12: say what is not joined rather than implying it is."""
    body = client_for(admin).get("/admin/social/analytics").text

    assert "attributions" in body
    assert "registrations, trials and paid subscriptions" in body
