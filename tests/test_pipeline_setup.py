"""The guided content pipeline: settings entered in the UI, the worker heartbeat, YouTube OAuth,
one-off generation, and the five step pages.

Nothing external is contacted. What is pinned is what would otherwise fail quietly: a secret
stored in plaintext, a UI value that never reaches `os.environ`, a cleared value that does not
restore the server's own, heavy jobs routed to a worker that is not there, a one-off run that
fires again next week.
"""
from __future__ import annotations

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

from growth_api.app import (auth, autopilot, jobs, llm, main, safe, settings,  # noqa: E402
                            social)
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import Verdict, oauth, youtube  # noqa: E402

from tests.test_social_meta import clean, make_destination, migrated, user  # noqa: E402,F401


@pytest.fixture(autouse=True)
def fresh_settings(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("SOCIAL_SECRET_KEY", Fernet.generate_key().decode())
    q("TRUNCATE app_settings, worker_heartbeats")
    q("TRUNCATE autopilot_runs, autopilot_plans RESTART IDENTITY CASCADE")
    settings.apply()
    settings._signature = None
    yield
    q("TRUNCATE app_settings, worker_heartbeats")
    settings.apply()
    settings._signature = None
    jobs.IS_WORKER = False


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


@pytest.fixture
def owner():
    u = user("pipe-owner@vyomquant.in", "owner")
    auth.CURRENT_USER.set(u)
    return u


# ------------------------------------------------------------------ settings store

def test_every_catalogued_secret_is_redacted_from_logs():
    for name, fld in settings.CATALOGUE.items():
        if fld.secret:
            assert name in safe.FIRST_PARTY_SECRET_ENVS, name


def test_catalogue_cannot_touch_infrastructure_secrets():
    for name in ("GROWTH_DB_URL", "SOCIAL_SECRET_KEY", "GROWTH_SECRET", "ADMIN_PASSWORD"):
        assert name not in settings.CATALOGUE
    with pytest.raises(settings.SettingError):
        settings.save("GROWTH_DB_URL", "postgresql://evil", user_id=None)


def test_secret_is_encrypted_at_rest_and_applied(monkeypatch):
    monkeypatch.delenv("PIXABAY_API_KEY", raising=False)
    assert settings.save("PIXABAY_API_KEY", "pixabay-secret-123", user_id=None) == "saved"
    row = one("SELECT value, secret FROM app_settings WHERE name = 'PIXABAY_API_KEY'")
    assert row["secret"] and row["value"].startswith("v1:")
    assert "pixabay-secret-123" not in row["value"]
    settings.refresh(force=True)
    assert os.environ["PIXABAY_API_KEY"] == "pixabay-secret-123"
    st = settings.status("PIXABAY_API_KEY")
    assert st["source"] == "set here" and st["value"] == "" and st["fingerprint"]


def test_empty_secret_keeps_the_stored_value():
    settings.save("XAI_API_KEY", "xai-abcdef", user_id=None)
    assert settings.save("XAI_API_KEY", "", user_id=None) == "unchanged"
    assert one("SELECT 1 AS x FROM app_settings WHERE name = 'XAI_API_KEY'")


def test_secret_refused_without_an_encryption_key(monkeypatch):
    monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
    monkeypatch.delenv("SOCIAL_SECRET_KEY_PREVIOUS", raising=False)
    with pytest.raises(settings.SettingError, match="SOCIAL_SECRET_KEY"):
        settings.save("TELEGRAM_BOT_TOKEN", "123:abc", user_id=None)
    assert not one("SELECT 1 AS x FROM app_settings")
    # Non-secret settings still work without a key.
    assert settings.save("YOUTUBE_ENABLED", "on", user_id=None) == "saved"


def test_clearing_restores_the_server_environment(monkeypatch):
    monkeypatch.setenv("YOUTUBE_PRIVACY", "unlisted")
    settings.save("YOUTUBE_PRIVACY", "public", user_id=None)
    settings.refresh(force=True)
    assert os.environ["YOUTUBE_PRIVACY"] == "public"
    assert settings.status("YOUTUBE_PRIVACY")["source"] == "set here"
    settings.clear("YOUTUBE_PRIVACY")
    settings.refresh(force=True)
    assert os.environ["YOUTUBE_PRIVACY"] == "unlisted"


def test_validation_names_the_problem():
    with pytest.raises(settings.SettingError, match="number"):
        settings.save("X_USD_PER_POST", "cheap", user_id=None)
    with pytest.raises(settings.SettingError, match="https"):
        settings.save("GROWTH_PUBLIC_URL", "http://x", user_id=None)
    with pytest.raises(settings.SettingError, match="choose"):
        settings.save("YOUTUBE_PRIVACY", "everyone", user_id=None)


def test_paid_veo_credentials_are_no_longer_settable_here():
    """Veo (billed per second) was replaced by the self-hosted GPU (Wan 2.2): its Google
    service-account key is no longer a Setup field, so nothing can switch the paid path on."""
    key = json.dumps({"type": "service_account", "project_id": "p", "private_key": "k"})
    with pytest.raises(settings.SettingError, match="cannot be changed here"):
        settings.save("GOOGLE_SERVICE_ACCOUNT_JSON", key, user_id=None)
    with pytest.raises(settings.SettingError, match="cannot be changed here"):
        settings.save("VEO_ENABLED", "true", user_id=None)


def test_switching_a_platform_on_in_the_ui_registers_its_connector(monkeypatch):
    from growth_api.app import publishing
    monkeypatch.delenv("BLUESKY_ENABLED", raising=False)
    monkeypatch.setenv("BLUESKY_HANDLE", "vq.bsky.social")
    monkeypatch.setenv("BLUESKY_APP_PASSWORD", "app-pass-123")
    social.register()
    assert "bluesky" not in publishing.CONNECTORS
    settings.save("BLUESKY_ENABLED", "true", user_id=None)
    settings.refresh(force=True)
    assert "bluesky" in publishing.CONNECTORS


# ------------------------------------------------------------------ worker heartbeat and routing

def test_heavy_jobs_wait_for_a_live_worker_when_this_host_cannot_render(monkeypatch):
    monkeypatch.delenv("JOB_EXCLUDE_KINDS", raising=False)
    monkeypatch.setattr(settings, "host_can_render", lambda: False)
    # No live worker (e.g. it is being rebuilt by a deploy): the work still waits for one. It
    # used to be claimed here and failed for want of Pillow/FFmpeg, which is what broke
    # carousels and renders in production during deploys.
    assert jobs._exclusions() == jobs.HEAVY_KINDS
    settings.beat("w1", "heavy", {"ffmpeg": [True, "ok"]})
    assert jobs._exclusions() == jobs.HEAVY_KINDS
    jobs.IS_WORKER = True
    assert jobs._exclusions() == ()  # the worker never defers to itself


def test_a_host_with_ffmpeg_keeps_rendering(monkeypatch):
    monkeypatch.delenv("JOB_EXCLUDE_KINDS", raising=False)
    monkeypatch.setattr(settings, "host_can_render", lambda: True)
    settings.beat("w1", "heavy", {"ffmpeg": [True, "ok"]})
    assert jobs._exclusions() == ()


def test_stale_worker_is_reported_offline(monkeypatch):
    monkeypatch.setattr(settings, "host_can_render", lambda: False)
    settings.beat("w1", "heavy", {"ffmpeg": [True, "ok"]})
    assert settings.video_engine()["where"] == "worker"
    q("UPDATE worker_heartbeats SET seen_at = now() - interval '1 hour'")
    engine = settings.video_engine()
    assert engine["where"] == "none" and not engine["can_render"]


# ------------------------------------------------------------------ YouTube OAuth

def test_youtube_connect_asks_for_offline_access(owner, monkeypatch):
    monkeypatch.setenv("YOUTUBE_CLIENT_ID", "cid")
    monkeypatch.setenv("YOUTUBE_CLIENT_SECRET", "cs")
    monkeypatch.delenv("YOUTUBE_REDIRECT_URI", raising=False)
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example.com")
    ok, why = oauth.configured("youtube")
    assert ok, why
    url = oauth.begin("youtube", org_id=1, user_id=owner["id"])
    assert url.startswith("https://accounts.google.com/")
    assert "access_type=offline" in url and "prompt=consent" in url
    assert "youtube.upload" in url
    assert ("redirect_uri=https%3A%2F%2Fgrowth.example.com%2Fadmin%2Fsocial%2Foauth%2Fyoutube"
            "%2Fcallback") in url


def test_youtube_identity_reads_the_channel(monkeypatch):
    from growth_api.app import connectors
    monkeypatch.setattr(connectors, "_json_request", lambda *a, **k: {
        "items": [{"id": "UC123", "snippet": {"title": "VyomQuant"}}]})
    assert oauth._identity(oauth.PROVIDERS["youtube"], "tok") == ("UC123", "VyomQuant")


def test_youtube_upload_uses_the_connected_account_token(owner):
    from growth_api.app import crypto
    acct = one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name,
                     status, token_ciphertext, connection_mode)
                  VALUES (1,'youtube','UC1','VQ','connected',%s,'oauth') RETURNING id""",
               (crypto.encrypt("refresh-from-oauth"),))
    dest = {"org_id": 1, "social_account_id": acct["id"], "secret_ciphertext": None}
    assert youtube._refresh_token(dest) == "refresh-from-oauth"


# ------------------------------------------------------------------ one-off generation

def test_run_once_fires_even_with_scheduling_off_and_only_once(owner, monkeypatch):
    monkeypatch.setenv("AUTOPILOT_ENABLED", "false")
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.setattr(llm, "draft_content", lambda topic, channel, angle=None, instruction=None:
                        {"title": "t", "body": "Backtests lie when fees are ignored. Model "
                                               "fees before trusting a curve."})
    dest = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    plan = autopilot.run_once(org_id=1, user=owner, fmt="text", destination_ids=[dest["id"]],
                              topic="fees")
    assert plan["one_off"] and plan["enabled"]
    assert one("SELECT 1 AS x FROM jobs WHERE kind = 'autopilot_generate'")
    result = autopilot.run_plan(plan["id"])
    assert result.get("item_id"), result
    again = one("SELECT enabled FROM autopilot_plans WHERE id = %s", (plan["id"],))
    assert again["enabled"] is False
    assert autopilot.run_plan(plan["id"]).get("skipped")
    assert all(not p["one_off"] for p in autopilot._plans(1))


def test_run_once_refuses_without_destinations(owner):
    with pytest.raises(ValueError, match="destination"):
        autopilot.run_once(org_id=1, user=owner, fmt="text", destination_ids=[999])


# ------------------------------------------------------------------ pages

@pytest.mark.parametrize("path", ["/admin/pipeline", "/admin/pipeline/setup",
                                  "/admin/pipeline/create", "/admin/pipeline/create?fmt=video",
                                  "/admin/pipeline/review", "/admin/pipeline/publish",
                                  "/admin/pipeline/results"])
def test_every_step_renders(owner, path):
    response = client_for(owner).get(path)
    assert response.status_code == 200, response.text[:500]
    assert "Content pipeline" in response.text
    assert "1 · Setup" in response.text


def test_setup_never_renders_a_secret(owner):
    settings.save("TELEGRAM_BOT_TOKEN", "999:very-secret-token", user_id=owner["id"])
    page = client_for(owner).get("/admin/pipeline/setup").text
    assert "very-secret-token" not in page
    assert "set here" in page


def test_saving_a_section_from_the_page(owner):
    client = client_for(owner)
    response = client.post("/admin/pipeline/settings/youtube",
                           data={"YOUTUBE_ENABLED": ["false", "true"], "YOUTUBE_CLIENT_ID": "abc",
                                 "YOUTUBE_CLIENT_SECRET": "sec-123456", "YOUTUBE_PRIVACY": "private"},
                           follow_redirects=False)
    assert response.status_code == 303 and "error" not in response.headers["location"]
    assert os.environ["YOUTUBE_ENABLED"] == "true"
    assert os.environ["YOUTUBE_CLIENT_ID"] == "abc"
    assert os.environ["YOUTUBE_CLIENT_SECRET"] == "sec-123456"
    # Unticking the switch sends only the hidden "false".
    client.post("/admin/pipeline/settings/youtube", data={"YOUTUBE_ENABLED": "false"},
                follow_redirects=False)
    assert os.environ["YOUTUBE_ENABLED"] == "false"


def test_viewer_cannot_save_settings():
    viewer = user("pipe-viewer@vyomquant.in", "viewer")
    response = client_for(viewer).post("/admin/pipeline/settings/ai",
                                       data={"XAI_API_KEY": "x"}, follow_redirects=False)
    assert response.status_code in (302, 303, 403)
    assert not one("SELECT 1 AS x FROM app_settings")


def test_quick_connect_creates_verifies_and_confirms(owner, monkeypatch):
    monkeypatch.setattr(social, "verify_destination", lambda did, org: Verdict(
        status="active", detail="bot can post", permissions=("post",)))
    response = client_for(owner).post(
        "/admin/pipeline/destinations/telegram",
        data={"external_destination_id": "@vyomquant", "destination_name": "Main",
              "destination_type": "channel", "connection_mode": "bot",
              "confirm_posting": "1"}, follow_redirects=False)
    assert response.status_code == 303, response.text
    dest = one("SELECT * FROM social_destinations WHERE platform = 'telegram'")
    assert dest["external_destination_id"] == "@vyomquant"
    assert dest["posting_confirmed_at"] is not None


def test_create_page_starts_a_run(owner, monkeypatch):
    dest = make_destination(owner, platform="telegram", external="@vq", name="VQ")
    response = client_for(owner).post(
        "/admin/pipeline/create/run",
        data={"format": "text", "destination_ids": str(dest["id"]), "topic": "fees",
              "angle": "educational"}, follow_redirects=False)
    assert response.status_code == 303 and "msg=" in response.headers["location"]
    assert one("SELECT 1 AS x FROM autopilot_plans WHERE one_off")


def test_pipeline_is_first_in_the_content_nav():
    from growth_api.app import nav
    groups, _ = nav.build_nav("owner", path="/admin/pipeline")
    content = next(g for g in groups if g.name == "Content")
    assert content.items[0].key == "pipeline"


def test_unconnected_platforms_are_offered_and_get_copy_drafts(owner, monkeypatch):
    from growth_api.app import pipeline

    make_destination(owner, platform="telegram", external="@vq", name="VQ")
    page = client_for(owner).get("/admin/pipeline/create").text
    assert 'name=draft_platforms value="x"' in page
    assert 'name=draft_platforms value="tiktok"' in page
    assert 'name=draft_platforms value="telegram"' not in page  # connected: posts automatically

    q("TRUNCATE drafts, content_batches RESTART IDENTITY CASCADE")
    monkeypatch.setattr(pipeline, "_in_background", lambda fn, name: fn())  # run inline
    monkeypatch.setattr(llm, "draft_content",
                        lambda topic, ch, angle=None, instruction=None:
                        {"title": f"{ch} title", "body": f"Walk-forward testing for {ch}."})
    response = client_for(owner).post(
        "/admin/pipeline/create/run",
        data={"format": "text", "topic": "walk-forward testing", "angle": "educational",
              "draft_platforms": ["x", "linkedin", "tiktok", "not-a-platform"]},
        follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/admin/studio/")
    channels = {r["channel"] for r in q("SELECT channel FROM drafts WHERE batch_id IS NOT NULL")}
    assert channels == {"x", "linkedin", "tiktok"}
    assert not one("SELECT 1 AS x FROM autopilot_plans WHERE one_off")  # nothing to auto-post


def test_review_lists_newest_copy_drafts_first_grouped_by_request(owner):
    """With more than a page of old drafts pending, a fresh request's drafts must still show,
    at the top, under their request, and the Create page links to them."""
    from growth_api.app.common import save_draft

    q("TRUNCATE drafts, content_batches RESTART IDENTITY CASCADE")
    for i in range(120):
        row = save_draft("content", "x", f"old post {i}", f"Old body {i}.")
        q("UPDATE drafts SET created_at = now() - interval '30 days' WHERE id = %s", (row["id"],))
    batch = one("INSERT INTO content_batches (topic, angle) VALUES (%s,'educational') RETURNING id",
                ("drag and drop strategy builder",))
    for ch in ("linkedin", "instagram"):
        row = save_draft("content", ch, f"Fresh {ch} post", "Build a strategy without code.")
        q("UPDATE drafts SET batch_id = %s WHERE id = %s", (batch["id"], row["id"]))

    page = client_for(owner).get("/admin/pipeline/review").text
    assert f'id="batch-{batch["id"]}"' in page
    assert "Request: drag and drop strategy builder" in page
    assert "(122" in page  # the real total, not the page size
    assert page.index("Fresh linkedin post") < page.index("old post")
    create = client_for(owner).get("/admin/pipeline/create").text
    assert f"/admin/pipeline/review#batch-{batch['id']}" in create
