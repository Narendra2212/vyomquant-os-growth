"""Native TikTok and Pinterest providers, against faked platform APIs.

Pinned:
- the OAuth flow speaks each platform's dialect (TikTok: client_key, comma scopes, credentials
  in the body; Pinterest: comma scopes, HTTP Basic) and stores the identity it reports;
- TikTok video goes up by FILE_UPLOAD in chunks and is reported only on PUBLISH_COMPLETE;
  a slow confirmation is re-checked by the sweep and never uploaded twice;
- TikTok privacy defaults to SELF_ONLY (the unaudited reality) and is checked against creator_info;
- a Pinterest destination named by board *name* is resolved to the board id on verify;
- a Pinterest pin without media is refused before any call.
Nothing contacts TikTok or Pinterest.
"""
from __future__ import annotations

import os
import urllib.parse

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import connectors, crypto, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import oauth, pinterest, rest, sweeps, tiktok  # noqa: E402

from tests.test_social_meta import (CLEAN, approved_target, clean, make_destination,  # noqa: E402,F401
                                    manager, migrated)


@pytest.fixture(autouse=True)
def switches(monkeypatch):
    for name, value in {"TIKTOK_ENABLED": "true", "TIKTOK_CLIENT_KEY": "ck",
                        "TIKTOK_CLIENT_SECRET": "cs", "TIKTOK_CONFIRM_SECONDS": "0",
                        "PINTEREST_ENABLED": "true", "PINTEREST_CLIENT_ID": "pid",
                        "PINTEREST_CLIENT_SECRET": "psec"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("TIKTOK_PRIVACY", raising=False)
    monkeypatch.delenv("POSTIZ_API_KEY", raising=False)


def connected(platform: str, *, org_id=1):
    return one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name,
                                               status, token_ciphertext, connection_mode)
                  VALUES (%s,%s,'acct','VQ','connected',%s,'oauth') RETURNING *""",
               (org_id, platform, crypto.encrypt("refresh-1")))


def destination(manager, platform, external, account):
    dest = make_destination(manager, platform=platform, external=external, name=external)
    q("UPDATE social_destinations SET social_account_id = %s WHERE id = %s",
      (account["id"], dest["id"]))
    q("UPDATE social_platform_targets SET account_id = %s", (account["id"],))
    return social.destination(dest["id"], 1)


def target_for(manager, dest, platform, account, with_media=None):
    target = approved_target(manager, dest, platform)
    q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
      (account["id"], target["id"]))
    if with_media:
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key)
                       VALUES (1,%s,'upload',%s,%s,11,%s,'k/x') RETURNING *""",
                    (with_media, f"x.{'mp4' if with_media == 'video' else 'jpg'}",
                     "video/mp4" if with_media == "video" else "image/jpeg",
                     f"sha-{with_media}-{target['id']}"))
        q("UPDATE social_content_items SET asset_id = %s WHERE id = %s",
          (asset["id"], target["item_id"]))
    return one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))


class FakeTikTok:
    def __init__(self, *, status="PUBLISH_COMPLETE", options=("SELF_ONLY",)):
        self.status, self.options = status, options
        self.calls, self.inits = [], 0

    def __call__(self, url, *, method="GET", headers=None, json_body=None, data=None,
                 content_type="", label="", timeout=None):
        self.calls.append({"url": url, "json": json_body})
        if "creator_info" in url:
            return rest.Reply(200, {"data": {"creator_username": "vyomquant",
                                             "privacy_level_options": list(self.options)},
                                    "error": {"code": "ok"}})
        if "video/init" in url:
            self.inits += 1
            return rest.Reply(200, {"data": {"publish_id": "p_1",
                                             "upload_url": "https://upload.tiktok/x"},
                                    "error": {"code": "ok"}})
        if "status/fetch" in url:
            return rest.Reply(200, {"data": {"status": self.status,
                                             "publicaly_available_post_id": [7300000000001]
                                             if self.status == "PUBLISH_COMPLETE" else []},
                                    "error": {"code": "ok"}})
        return rest.Reply(200, {})


@pytest.fixture
def no_network(monkeypatch, tmp_path):
    """Tokens refresh to 'acc'; storage returns a small file; chunk PUTs are recorded."""
    monkeypatch.setattr(oauth, "access_token", lambda account: "acc")
    sample = tmp_path / "x.mp4"
    sample.write_bytes(b"0123456789A")

    def fetch_to(key, dest):
        dest.write_bytes(sample.read_bytes())
        return dest
    monkeypatch.setattr(tiktok.storage, "fetch_to", fetch_to)
    puts = []
    monkeypatch.setattr(tiktok, "_put_chunks",
                        lambda url, path, size, chunk, count, mime: puts.append(
                            (size, chunk, count)))
    return puts


# ---------------------------------------------------------------- oauth dialects

def test_tiktok_authorize_url_uses_client_key_and_comma_scopes(monkeypatch, manager):
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example")
    url = oauth.begin("tiktok", org_id=1, user_id=manager["id"])
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert url.startswith("https://www.tiktok.com/v2/auth/authorize/")
    assert params["client_key"] == "ck" and "client_id" not in params
    assert params["scope"] == "user.info.basic,video.publish,video.upload"
    assert params["redirect_uri"] == "https://growth.example/admin/social/oauth/tiktok/callback"


def test_tiktok_token_exchange_sends_credentials_in_the_body(monkeypatch, manager):
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example")
    url = oauth.begin("tiktok", org_id=1, user_id=manager["id"])
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    sent = []

    def fake_json(url, *, method="GET", data=None, platform="", timeout=None, headers=None):
        sent.append({"url": url, "data": data, "headers": headers or {}})
        if "oauth/token" in url:
            return {"access_token": "a", "refresh_token": "r", "scope": "video.publish"}
        return {"data": {"user": {"open_id": "oid-1", "display_name": "VyomQuant"}}}
    monkeypatch.setattr(connectors, "_json_request", fake_json)
    account = oauth.complete("tiktok", code="c", state=state, org_id=1, user_id=manager["id"])
    assert account["external_id"] == "oid-1" and account["display_name"] == "VyomQuant"
    body = dict(urllib.parse.parse_qsl(sent[0]["data"].decode()))
    assert body["client_key"] == "ck" and body["client_secret"] == "cs"
    assert "Authorization" not in sent[0]["headers"]


def test_tiktok_error_reply_with_http_200_is_an_error(monkeypatch, manager):
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example")
    url = oauth.begin("tiktok", org_id=1, user_id=manager["id"])
    state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))["state"]
    monkeypatch.setattr(connectors, "_json_request",
                        lambda *a, **k: {"error": "invalid_grant",
                                         "error_description": "code expired"})
    with pytest.raises(oauth.OAuthError, match="code expired"):
        oauth.complete("tiktok", code="c", state=state, org_id=1, user_id=manager["id"])


def test_pinterest_uses_basic_auth_and_comma_scopes(monkeypatch, manager):
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example")
    url = oauth.begin("pinterest", org_id=1, user_id=manager["id"])
    params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert params["client_id"] == "pid" and "," in params["scope"]
    extra, headers = oauth._client_fields(oauth.PROVIDERS["pinterest"])
    assert extra == {} and headers["Authorization"].startswith("Basic ")


# ---------------------------------------------------------------- tiktok publishing

def test_tiktok_registers_off_by_default(monkeypatch):
    monkeypatch.delenv("TIKTOK_ENABLED")
    live = social.register()
    assert "tiktok" in social.PROVIDERS and "tiktok" not in live


def test_tiktok_video_uploads_and_confirms(monkeypatch, manager, no_network):
    fake = FakeTikTok()
    monkeypatch.setattr(rest, "call", fake)
    social.register()
    account = connected("tiktok")
    dest = destination(manager, "tiktok", "me", account)
    q("UPDATE social_destinations SET metadata = '{\"username\": \"vyomquant\"}' WHERE id = %s",
      (dest["id"],))
    target = target_for(manager, dest, "tiktok", account, with_media="video")
    out = publishing.publish_target(target["id"])
    assert out == {"published": "tiktok", "post_id": "7300000000001"}
    init = next(c for c in fake.calls if "video/init" in c["url"])
    assert init["json"]["source_info"]["source"] == "FILE_UPLOAD"
    assert init["json"]["post_info"]["privacy_level"] == "SELF_ONLY"
    assert no_network == [(11, 11, 1)]
    row = one("SELECT external_url FROM social_platform_targets WHERE id = %s", (target["id"],))
    assert row["external_url"] == "https://www.tiktok.com/@vyomquant/video/7300000000001"


def test_tiktok_slow_confirmation_is_rechecked_not_reuploaded(monkeypatch, manager, no_network):
    fake = FakeTikTok(status="PROCESSING_UPLOAD")
    monkeypatch.setattr(rest, "call", fake)
    social.register()
    account = connected("tiktok")
    dest = destination(manager, "tiktok", "me", account)
    target = target_for(manager, dest, "tiktok", account, with_media="video")
    out = publishing.publish_target(target["id"])
    assert "still processing" in out["failed"]
    fake.status = "PUBLISH_COMPLETE"
    sweeps.sweep_unconfirmed()
    job = one("SELECT * FROM jobs WHERE kind = 'social_confirm'")
    sweeps.confirm_job(job)
    assert one("SELECT status FROM social_platform_targets WHERE id = %s",
               (target["id"],))["status"] == "published"
    assert fake.inits == 1 and len(no_network) == 1


def test_tiktok_without_media_is_refused(monkeypatch, manager, no_network):
    fake = FakeTikTok()
    monkeypatch.setattr(rest, "call", fake)
    account = connected("tiktok")
    dest = destination(manager, "tiktok", "me", account)
    target = target_for(manager, dest, "tiktok", account)
    assert "no media" in tiktok.publish(target, dest)["error"]
    assert fake.inits == 0


def test_tiktok_verify_checks_the_privacy_against_creator_info(monkeypatch, manager, no_network):
    monkeypatch.setenv("TIKTOK_PRIVACY", "PUBLIC_TO_EVERYONE")
    monkeypatch.setattr(rest, "call", FakeTikTok(options=("SELF_ONLY",)))
    account = connected("tiktok")
    dest = destination(manager, "tiktok", "me", account)
    verdict = tiktok.verify(dest)
    assert verdict.status == "needs_permission" and "PUBLIC_TO_EVERYONE" in verdict.detail


def test_tiktok_chunk_plan_follows_the_documented_limits():
    assert tiktok._plan_chunks(10) == (10, 1)
    assert tiktok._plan_chunks(64 * 1024 * 1024) == (64 * 1024 * 1024, 1)
    size = 105 * 1024 * 1024
    chunk, count = tiktok._plan_chunks(size)
    assert chunk == 10 * 1024 * 1024 and count == 10      # the last chunk absorbs 5 MB


# ---------------------------------------------------------------- pinterest

class FakePinterest:
    def __init__(self):
        self.calls = []

    def __call__(self, url, *, method="GET", headers=None, json_body=None, data=None,
                 content_type="", label="", timeout=None):
        self.calls.append({"url": url, "method": method, "json": json_body})
        if "/boards" in url:
            return rest.Reply(200, {"items": [{"id": "111", "name": "Trading Tips"},
                                              {"id": "222", "name": "Other"}]})
        if url.endswith("/pins") and method == "POST":
            return rest.Reply(201, {"id": "9001"})
        return rest.Reply(200, {})


def test_pinterest_board_name_is_resolved_on_verify(monkeypatch, manager):
    monkeypatch.setattr(oauth, "access_token", lambda account: "acc")
    monkeypatch.setattr(rest, "call", FakePinterest())
    social.register()
    account = connected("pinterest")
    dest = destination(manager, "pinterest", "trading tips", account)
    verdict = social.verify_destination(dest["id"], 1)
    assert verdict.status == "active"
    assert social.destination(dest["id"], 1)["metadata"]["board_id"] == "111"


def test_pinterest_image_pin_goes_to_the_resolved_board(monkeypatch, manager):
    monkeypatch.setattr(oauth, "access_token", lambda account: "acc")
    fake = FakePinterest()
    monkeypatch.setattr(rest, "call", fake)
    monkeypatch.setattr(connectors, "_fetch_bytes",
                        lambda asset, max_bytes, platform: (b"jpegbytes", "x.jpg", "image/jpeg"))
    social.register()
    account = connected("pinterest")
    dest = destination(manager, "pinterest", "Trading Tips", account)
    social.verify_destination(dest["id"], 1)
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    target = target_for(manager, social.destination(dest["id"], 1), "pinterest", account,
                        with_media="image")
    out = publishing.publish_target(target["id"])
    assert out == {"published": "pinterest", "post_id": "9001"}
    pin = next(c for c in fake.calls if c["url"].endswith("/pins"))
    assert pin["json"]["board_id"] == "111"
    assert pin["json"]["media_source"]["source_type"] == "image_base64"
    assert pin["json"]["description"] == CLEAN


def test_pinterest_without_media_is_refused(monkeypatch, manager):
    monkeypatch.setattr(oauth, "access_token", lambda account: "acc")
    fake = FakePinterest()
    monkeypatch.setattr(rest, "call", fake)
    account = connected("pinterest")
    dest = destination(manager, "pinterest", "111", account)
    target = target_for(manager, dest, "pinterest", account)
    assert "needs an image or a video" in pinterest.publish(target, dest)["error"]
    assert not any(c["url"].endswith("/pins") for c in fake.calls)


# ---------------------------------------------------------------- the review pages

@pytest.mark.parametrize("path,needle", [("/legal/privacy", "Limited Use"),
                                         ("/legal/terms", "Terms of service"),
                                         ("/legal/data-deletion", "Disconnect")])
def test_policy_pages_are_public(path, needle):
    from fastapi.testclient import TestClient
    from growth_api.app import main
    reply = TestClient(main.app).get(path, follow_redirects=False)
    assert reply.status_code == 200 and needle in reply.text


def test_setup_names_the_exact_redirect_uris(monkeypatch):
    from growth_api.app import settings
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example")
    steps = " ".join(settings.SECTION_BY_KEY["tiktok"].steps)
    assert "/admin/social/oauth/tiktok/callback" in steps and "/legal/privacy" in steps
    assert oauth.redirect_uri("pinterest") == \
        "https://growth.example/admin/social/oauth/pinterest/callback"
