"""Three things that were computed and never shown, and one that was shown and never sent.

Each of these was a column or a calculation that already worked, with nothing reading it. They
are grouped because they share that shape, and because the failure mode is the same in all four:
nothing throws, nothing logs, and an operator simply never learns something the system knows.

  * `media_assets` could be filtered by approval and no row said which side of the filter it was
    on, so narrowing to "not approved" told you nothing about any individual row.
  * The library had no previews at all, so reviewing a fifteen-second clip meant downloading it
    and opening it in something else.
  * `obs_upload_sessions.received_bytes` was written on every chunk and read by nobody. A 2 GB
    recording over a domestic uplink is twenty minutes of apparent silence, which is
    indistinguishable from a stuck agent.
  * Budget alerts were computed on the usage page, so an operator who did not open that page
    learned about an overrun when the refusals started -- the exact opposite of what a threshold
    below the ceiling is for.

THE ASSERTION THAT MATTERS MOST is `test_the_filter_and_the_column_cannot_disagree`. The approval
state is a subquery in two places -- the WHERE clause and the SELECT -- and if they drift, a row
renders "approved" while the filter excludes it, or the reverse. Both are built from one
fragment, and this is the test that keeps them that way.
"""

import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")
os.environ.setdefault("GROWTH_SECRET", "test-secret-test-secret-test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import (auth, creative, main, media, migrate,  # noqa: E402
                            obsdevice, storage)
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


@pytest.fixture(autouse=True)
def local_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "MEDIA_BACKEND", "local")
    monkeypatch.setattr(storage, "MEDIA_ROOT", tmp_path / "media")


def make_org():
    tag = secrets.token_hex(4)
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING *",
               (f"Lib org {tag}", f"liborg-{tag}"))["id"]


def make_user(role="admin", org_id=None):
    tag = _RUN + secrets.token_hex(3)
    if org_id is None:
        org_id = make_org()
    return one("""INSERT INTO users (email, name, role, active, org_id)
                  VALUES (%s,%s,%s,true,%s) RETURNING *""",
               (f"lib-{tag}@x.test", f"Lib {role}", role, org_id))


def client_for(user):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


def make_asset(org_id, *, kind="video", filename="clip.mp4", mime="video/mp4"):
    return one("""INSERT INTO media_assets
                    (org_id, kind, origin, provider, filename, mime, bytes, sha256, storage_key)
                  VALUES (%s,%s,'upload','upload',%s,%s,1024,%s,%s) RETURNING *""",
               (org_id, kind, filename, mime, secrets.token_hex(32),
                f"a/{secrets.token_hex(8)}"))


def make_item(org_id, asset_id, user_id, status):
    return one("""INSERT INTO social_content_items
                    (org_id, title, body, asset_id, status, created_by)
                  VALUES (%s,'T','b',%s,%s,%s) RETURNING *""",
               (org_id, asset_id, status, user_id))


# ---------------------------------------------------------------------------------------------
# approval state
# ---------------------------------------------------------------------------------------------

class TestApprovalColumn:

    def test_an_asset_with_no_draft_reports_no_draft(self):
        user = make_user()
        make_asset(user["org_id"])
        row = media.list_assets(user["org_id"])[0]
        assert row["approved"] is False
        assert int(row["items"]) == 0
        assert "no draft" in media._approval_pill(row)

    def test_an_asset_in_review_is_distinguished_from_one_with_no_draft(self):
        """Different situations for the reader: the first needs copy written, the second needs a
        reviewer. Collapsing both into "not approved" hides which."""
        user = make_user()
        asset = make_asset(user["org_id"])
        make_item(user["org_id"], asset["id"], user["id"], "awaiting_review")
        row = media.list_assets(user["org_id"])[0]
        assert row["approved"] is False
        assert int(row["items"]) == 1
        assert "in review" in media._approval_pill(row)

    @pytest.mark.parametrize("status", ["approved", "scheduled", "publishing", "complete"])
    def test_every_downstream_status_counts_as_approved(self, status):
        """`publishing` and `complete` count because both are downstream of an approval that
        happened: an asset whose post has gone out is certainly approved."""
        user = make_user()
        asset = make_asset(user["org_id"])
        make_item(user["org_id"], asset["id"], user["id"], status)
        row = media.list_assets(user["org_id"])[0]
        assert row["approved"] is True
        assert "approved" in media._approval_pill(row)

    @pytest.mark.parametrize("status", ["preparing", "awaiting_review", "changes_requested",
                                        "cancelled"])
    def test_no_other_status_counts_as_approved(self, status):
        user = make_user()
        asset = make_asset(user["org_id"])
        make_item(user["org_id"], asset["id"], user["id"], status)
        assert media.list_assets(user["org_id"])[0]["approved"] is False

    def test_the_filter_and_the_column_cannot_disagree(self):
        """The assertion this file exists for.

        The approval state is a subquery used in both the WHERE clause and the SELECT. If the
        two ever hold different status lists, a row renders "approved" while the filter excludes
        it -- or worse, the reverse. Asserted by checking that every row the filter returns also
        reports the matching column value, for both sides of the filter.
        """
        user = make_user()
        for status in ("approved", "scheduled", "preparing", "cancelled", None):
            asset = make_asset(user["org_id"])
            if status:
                make_item(user["org_id"], asset["id"], user["id"], status)

        for row in media.list_assets(user["org_id"], approval="approved"):
            assert row["approved"] is True, row["filename"]
        for row in media.list_assets(user["org_id"], approval="unapproved"):
            assert row["approved"] is False, row["filename"]

        total = len(media.list_assets(user["org_id"]))
        split = (len(media.list_assets(user["org_id"], approval="approved"))
                 + len(media.list_assets(user["org_id"], approval="unapproved")))
        assert split == total, "the two filters do not partition the library"

    def test_the_status_list_has_one_definition(self):
        """Read from the module rather than retyped here, so this test cannot be the second
        copy of the thing it is checking for."""
        assert media.APPROVED_ITEM_STATUSES
        for status in media.APPROVED_ITEM_STATUSES:
            assert f"'{status}'" in media._APPROVED_ITEM

    def test_the_listing_renders_the_state(self):
        user = make_user()
        asset = make_asset(user["org_id"])
        make_item(user["org_id"], asset["id"], user["id"], "approved")
        body = client_for(user).get("/admin/media").text
        assert "Approval" in body
        assert "approved" in body


# ---------------------------------------------------------------------------------------------
# previews
# ---------------------------------------------------------------------------------------------

class TestPreviews:

    def test_an_image_gets_a_real_thumbnail_in_the_listing(self):
        user = make_user()
        make_asset(user["org_id"], kind="image", filename="logo.png", mime="image/png")
        body = client_for(user).get("/admin/media").text
        assert "<img" in body
        assert "loading=\"lazy\"" in body or "loading=lazy" in body

    def test_a_video_does_not_get_forty_players_in_the_listing(self):
        """A bandwidth decision, not an oversight: forty `<video>` elements would each open a
        range request against the storage backend to draw one table."""
        user = make_user()
        for _ in range(3):
            make_asset(user["org_id"], kind="video")
        body = client_for(user).get("/admin/media").text
        assert "<video" not in body

    def test_a_video_gets_a_player_on_its_own_page(self):
        """Which is where somebody who wants to watch something actually goes."""
        user = make_user()
        asset = make_asset(user["org_id"], kind="video")
        body = client_for(user).get(f"/admin/media/{asset['id']}").text
        assert "<video" in body
        assert "preload=\"metadata\"" in body or 'preload="metadata"' in body

    def test_an_image_gets_an_image_on_its_own_page(self):
        user = make_user()
        asset = make_asset(user["org_id"], kind="image", filename="a.png", mime="image/png")
        body = client_for(user).get(f"/admin/media/{asset['id']}").text
        assert "<img" in body

    def test_audio_gets_an_audio_player(self):
        user = make_user()
        asset = make_asset(user["org_id"], kind="audio", filename="vo.mp3", mime="audio/mpeg")
        body = client_for(user).get(f"/admin/media/{asset['id']}").text
        assert "<audio" in body

    def test_a_document_offers_a_download_rather_than_a_broken_player(self):
        user = make_user()
        asset = make_asset(user["org_id"], kind="document", filename="brief.pdf",
                           mime="application/pdf")
        body = client_for(user).get(f"/admin/media/{asset['id']}").text
        assert "Download" in body

    def test_the_preview_uses_the_authenticated_route(self):
        """No public URL is minted and nothing is proxied through a new path, so an asset is
        exactly as private as it was before it could be previewed."""
        user = make_user()
        asset = make_asset(user["org_id"], kind="video")
        body = client_for(user).get(f"/admin/media/{asset['id']}").text
        assert f"/admin/media/{asset['id']}/download" in body

    def test_a_preview_is_not_reachable_without_a_session(self):
        user = make_user()
        asset = make_asset(user["org_id"], kind="image", filename="a.png", mime="image/png")
        response = TestClient(main.app).get(f"/admin/media/{asset['id']}/download",
                                            follow_redirects=False)
        assert response.status_code in (303, 403)


# ---------------------------------------------------------------------------------------------
# upload progress
# ---------------------------------------------------------------------------------------------

def make_recording(org_id, *, received=None, declared=None, upload_status="open"):
    device = one("""INSERT INTO obs_devices (org_id, device_name, device_status)
                    VALUES (%s,%s,'approved') RETURNING *""",
                 (org_id, f"ws-{secrets.token_hex(3)}"))
    recording = one("""INSERT INTO obs_recordings
                         (org_id, device_id, title, recording_status)
                       VALUES (%s,%s,'Walkthrough','uploading') RETURNING *""",
                    (org_id, device["id"]))
    if declared:
        q("""INSERT INTO obs_upload_sessions
               (org_id, device_id, recording_id, filename, declared_bytes, sha256,
                chunk_bytes, received_bytes, status, expires_at)
             VALUES (%s,%s,%s,'rec.mkv',%s,%s,1048576,%s,%s, now() + interval '1 day')""",
          (org_id, device["id"], recording["id"], declared, secrets.token_hex(32),
           received or 0, upload_status))
    return recording


class TestUploadProgress:

    def test_progress_is_reported_while_an_upload_is_in_flight(self):
        user = make_user()
        make_recording(user["org_id"], received=250 * 1048576, declared=1000 * 1048576)
        row = obsdevice.list_recordings(user["org_id"])[0]
        assert obsdevice.upload_progress(row) == "25% (250 of 1000 MB)"

    def test_a_completed_upload_reports_nothing(self):
        """Once the asset exists the progress is noise: the row says stored."""
        user = make_user()
        make_recording(user["org_id"], received=100, declared=100,
                       upload_status="completed")
        row = obsdevice.list_recordings(user["org_id"])[0]
        assert obsdevice.upload_progress(row) == ""

    def test_a_recording_with_no_upload_reports_nothing(self):
        user = make_user()
        make_recording(user["org_id"])
        row = obsdevice.list_recordings(user["org_id"])[0]
        assert obsdevice.upload_progress(row) == ""

    @pytest.mark.parametrize("status", ["failed", "expired"])
    def test_a_broken_upload_says_so_rather_than_showing_a_percentage(self, status):
        user = make_user()
        make_recording(user["org_id"], received=10, declared=100, upload_status=status)
        row = obsdevice.list_recordings(user["org_id"])[0]
        assert obsdevice.upload_progress(row) == f"upload {status}"

    def test_progress_never_exceeds_one_hundred_percent(self):
        """Defensive: `received_bytes` is incremented per chunk and a replayed chunk would
        otherwise render as 130%."""
        user = make_user()
        make_recording(user["org_id"], received=150, declared=100)
        row = obsdevice.list_recordings(user["org_id"])[0]
        assert obsdevice.upload_progress(row).startswith("100%")

    def test_one_recording_appears_once_despite_several_upload_sessions(self):
        """A retried transfer is a second session, and a plain join would return the recording
        once per session. This is why the join is lateral and takes only the newest.

        The first session is `failed` rather than `open`, because `uq_obs_upload_live` already
        permits only one live upload per recording -- so the real multi-session case is a failed
        attempt followed by a fresh one, which is exactly what a resumed transfer looks like.
        """
        user = make_user()
        recording = make_recording(user["org_id"], received=10, declared=100,
                                   upload_status="failed")
        device = one("SELECT device_id FROM obs_recordings WHERE id = %s",
                     (recording["id"],))["device_id"]
        q("""INSERT INTO obs_upload_sessions
               (org_id, device_id, recording_id, filename, declared_bytes, sha256,
                chunk_bytes, received_bytes, status, expires_at)
             VALUES (%s,%s,%s,'rec.mkv',100,%s,1048576,60,'open', now() + interval '1 day')""",
          (user["org_id"], device, recording["id"], secrets.token_hex(32)))
        rows = [r for r in obsdevice.list_recordings(user["org_id"])
                if r["id"] == recording["id"]]
        assert len(rows) == 1, "the recording was duplicated once per upload session"
        assert obsdevice.upload_progress(rows[0]).startswith("60%")

    def test_the_page_shows_progress(self):
        user = make_user()
        make_recording(user["org_id"], received=250 * 1048576, declared=1000 * 1048576)
        body = client_for(user).get("/admin/creative/obs").text
        assert "25%" in body


# ---------------------------------------------------------------------------------------------
# budget alerts
# ---------------------------------------------------------------------------------------------

def set_budget(org_id, provider="vizard", monthly=100, alert_at=0.8, enabled=True):
    return one("""INSERT INTO creative_budgets
                    (org_id, provider, monthly_usd, alert_at, enabled)
                  VALUES (%s,%s,%s,%s,%s) RETURNING *""",
               (org_id, provider, monthly, alert_at, enabled))


def spend(org_id, amount, provider="vizard"):
    creative.record_usage(org_id=org_id, provider=provider, operation_type="test",
                          units=1, unit="minute", estimated=amount)


class TestBudgetAlerts:

    def test_spend_below_the_threshold_raises_nothing(self):
        user = make_user()
        set_budget(user["org_id"])
        spend(user["org_id"], 50)
        assert creative.budget_alerts(user["org_id"]) == []

    def test_spend_at_the_threshold_raises_an_alert(self):
        user = make_user()
        set_budget(user["org_id"])
        spend(user["org_id"], 80)
        alerts = creative.budget_alerts(user["org_id"])
        assert len(alerts) == 1
        assert alerts[0]["exceeded"] is False
        assert "80.00" in alerts[0]["message"]

    def test_spend_over_the_ceiling_is_marked_exceeded(self):
        """A separate state because "approaching" and "refusing new work" are different facts,
        and the second is the one that explains why a job stopped."""
        user = make_user()
        set_budget(user["org_id"])
        spend(user["org_id"], 120)
        alerts = creative.budget_alerts(user["org_id"])
        assert alerts[0]["exceeded"] is True

    def test_a_disabled_budget_raises_nothing(self):
        user = make_user()
        set_budget(user["org_id"], enabled=False)
        spend(user["org_id"], 500)
        assert creative.budget_alerts(user["org_id"]) == []

    def test_a_budget_with_no_ceiling_raises_nothing(self):
        user = make_user()
        set_budget(user["org_id"], monthly=None)
        spend(user["org_id"], 500)
        assert creative.budget_alerts(user["org_id"]) == []

    def test_only_administrators_are_notified(self):
        """A cost ceiling is an administrative concern: an editor cannot change a budget, so
        telling them it is nearly spent is a notification they can do nothing with."""
        org = make_org()
        admin = make_user("admin", org)
        owner = make_user("owner", org)
        editor = make_user("editor", org)
        viewer = make_user("viewer", org)
        audience = creative._budget_audience(org)
        assert {admin["id"], owner["id"]} <= audience
        assert editor["id"] not in audience
        assert viewer["id"] not in audience

    def test_the_sweep_notifies(self):
        org = make_org()
        admin = make_user("admin", org)
        set_budget(org)
        spend(org, 90)
        result = creative.usage_alert_job({})
        assert result["notifications_sent"] >= 1
        row = one("""SELECT * FROM notifications WHERE user_id = %s
                      ORDER BY id DESC LIMIT 1""", (admin["id"],))
        assert row is not None
        assert "vizard" in (row["title"] + row["body"]).lower()

    def test_the_sweep_does_not_notify_twice_for_the_same_month(self):
        """The assertion that makes this bearable to receive. A daily sweep that notified
        unconditionally would send the same sentence every morning, and the fourth one teaches
        people to ignore the first."""
        org = make_org()
        make_user("admin", org)
        set_budget(org)
        spend(org, 90)
        first = creative.usage_alert_job({})["notifications_sent"]
        second = creative.usage_alert_job({})["notifications_sent"]
        assert first >= 1
        assert second == 0

    def test_crossing_the_ceiling_notifies_again(self):
        """Because it is a different fact from approaching it."""
        org = make_org()
        make_user("admin", org)
        set_budget(org)
        spend(org, 90)
        creative.usage_alert_job({})
        spend(org, 50)
        assert creative.usage_alert_job({})["notifications_sent"] >= 1

    def test_an_org_with_no_administrator_is_skipped_rather_than_failing(self):
        org = make_org()
        make_user("editor", org)
        set_budget(org)
        spend(org, 500)
        assert creative.usage_alert_job({})["notifications_sent"] == 0

    def test_the_usage_page_still_shows_the_same_alerts(self):
        """The page and the sweep read one function, so they cannot disagree about what counts
        as an alert."""
        user = make_user("admin")
        set_budget(user["org_id"])
        spend(user["org_id"], 95)
        body = client_for(user).get("/admin/creative/usage").text
        assert "95.00" in body

    def test_the_sweep_route_queues_the_alert(self):
        """Ordered after the rollup: the rollup writes this month's storage figure and the alert
        reads the ledger, so alerting first would compare against yesterday's total."""
        source = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(source, "growth_api", "app", "creative.py"),
                  encoding="utf-8") as fh:
            body = fh.read()
        # The tuple only. The comment above it explains the ordering and necessarily mentions
        # both names, so searching the whole block finds the explanation rather than the code.
        start = body.index("kinds = (", body.index("def sweep_route("))
        tuple_text = body[start:body.index(")", start)]
        assert "creative_usage_alert" in tuple_text
        assert tuple_text.index("creative_usage_rollup") < tuple_text.index(
            "creative_usage_alert")
