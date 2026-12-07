"""Facebook Pages, Instagram and Threads: the Meta providers.

WHAT THESE TESTS ARE ABOUT.

Not "does urllib work". The things worth pinning here are the ones that were genuinely easy to
get wrong and would fail silently in production:

- Threads goes to its own host on its own version track. A Graph-versioned Threads URL 404s in a
  way that reads like a permissions problem.
- Meta's error *codes* decide the exception type, because the messages are localised. A dead
  token has to land as something whose remedy is "reconnect", not "retry".
- Instagram refuses a text-only item by name. There is no such post, and discovering that from a
  Meta field error is a bad afternoon.
- A container is not a post. A publish that never happens must not be recorded as published.
- Tokens go in a header, never a query string, so one cannot reach an access log.
"""
from __future__ import annotations

import json
import os
import urllib.error

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, connectors, crypto, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import facebook, instagram, meta, threads  # noqa: E402

#: A Fernet key generated for these tests only. Not a credential: it protects nothing and
#: decrypts nothing outside this file.
TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="

CLEAN = ("A plain explanation of one idea, written for this audience, with no promises about "
         "returns and nothing that needs a disclaimer.")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


# ---------------------------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------------------------

def user(email, role="manager", org_id=1):
    return one("""INSERT INTO users (email, name, role, org_id, password_hash)
                  VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
               (email, email.split("@")[0], role, org_id))


@pytest.fixture
def manager():
    u = user("meta-mgr@vyomquant.in", "manager")
    auth.CURRENT_USER.set(u)
    return u


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    """A clean database and every Meta platform on, unless a test says otherwise."""
    q("""TRUNCATE social_account_health, social_platform_post_data, social_approvals,
          social_platform_targets, social_destinations, social_content_items, social_accounts,
          media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    q("""UPDATE organisations SET auto_publish_enabled = false,
                                  require_second_reviewer = false WHERE id = 1""")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.delenv("SOCIAL_SECRET_KEY_PREVIOUS", raising=False)
    for name in ("FACEBOOK_ENABLED", "THREADS_ENABLED", "INSTAGRAM_ENABLED"):
        monkeypatch.setenv(name, "true")
    monkeypatch.setenv("FB_GRAPH_VERSION", "v26.0")
    monkeypatch.setenv("GROWTH_SECRET", "test-secret")
    monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example")
    monkeypatch.delenv("INSTAGRAM_GRAPH_HOST", raising=False)
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def make_destination(manager, *, platform, external, name, secret="tok-123", org_id=1):
    account = one("""INSERT INTO social_accounts
                       (org_id, platform, external_id, display_name, connection_mode)
                     VALUES (%s,%s,%s,'VyomQuant',%s) RETURNING *""",
                  (org_id, platform, f"acct-{platform}", "api"))
    dest = social.create_destination(
        org_id=org_id, account_id=account["id"], platform=platform,
        external_destination_id=external, destination_name=name, connection_mode="api",
        secret=secret, created_by=manager["id"])
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], org_id, manager)
    social.set_community_rules(
        dest["id"], org_id, promotional_allowed=True, requires_moderator_approval=False,
        min_hours_between_posts=0, rules_url="", guidelines="",
        allowed_content_types=["text"])
    return social.destination(dest["id"], org_id)


def approved_target(manager, dest, platform, body=CLEAN):
    item = publishing.create_item(org_id=1, creator=manager, title="T", body=body,
                                  platforms=[platform])
    q("""UPDATE social_platform_targets
            SET destination_id = %s, status = 'approved', body = %s
          WHERE item_id = %s""", (dest["id"], body, item["id"]))
    return one("""SELECT * FROM social_platform_targets
                   WHERE item_id = %s AND destination_id = %s""", (item["id"], dest["id"]))


class FakeMeta:
    """A stand-in for `meta.request` that records calls and replays queued replies."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", params=None, form=None, token="", timeout=None):
        self.calls.append({"url": url, "method": method, "params": params or {},
                           "form": form or {}, "token": token})
        if not self.replies:
            return {}
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


# ---------------------------------------------------------------------------------------------
# hosts and versions
# ---------------------------------------------------------------------------------------------

class TestHostsAndVersions:
    def test_threads_is_on_its_own_host_and_track(self):
        """Not graph.facebook.com, and not the Graph version.

        A Threads call on the Graph host answers 404, which reads like a deleted object rather
        than a wrong base URL -- an hour nobody should have to lose twice.
        """
        url = meta.threads_url("1234/threads")
        assert url.startswith("https://graph.threads.net/v1.0/")
        assert "graph.facebook.com" not in url
        assert "v26.0" not in url

    def test_the_graph_version_is_configuration(self, monkeypatch):
        monkeypatch.setenv("FB_GRAPH_VERSION", "v99.0")
        assert "/v99.0/" in meta.graph_url("me")
        # Threads is unaffected, which is the point of the separate helper.
        assert "/v1.0/" in meta.threads_url("me")

    def test_an_unset_version_falls_back_to_the_verified_default(self, monkeypatch):
        monkeypatch.delenv("FB_GRAPH_VERSION", raising=False)
        assert meta.DEFAULT_GRAPH_VERSION in meta.graph_url("me")


# ---------------------------------------------------------------------------------------------
# error mapping
# ---------------------------------------------------------------------------------------------

def http_error(code: int, payload: dict):
    return urllib.error.HTTPError(
        "https://graph.facebook.com/v26.0/x", code, "err", {},
        _Body(json.dumps(payload).encode()))


class _Body:
    """A minimal file-like for HTTPError's `fp`. `close` is real because HTTPError wraps it in
    tempfile machinery that calls it during garbage collection."""

    def __init__(self, raw):
        self._raw = raw

    def read(self, _n=None):
        return self._raw

    def close(self):
        return None


class TestErrorMapping:
    def test_a_dead_token_is_its_own_type_because_the_remedy_differs(self):
        """190 means reconnect, not retry. Retrying sends the same dead token forever."""
        exc = meta._error_from(http_error(400, {"error": {"code": 190, "message": "expired"}}))
        assert isinstance(exc, meta.TokenExpired)
        assert "reconnect" in str(exc).lower()

    @pytest.mark.parametrize("code", sorted(meta.RATE_LIMIT_CODES))
    def test_every_documented_throttle_code_maps_to_rate_limited(self, code):
        exc = meta._error_from(http_error(400, {"error": {"code": code, "message": "slow"}}))
        assert isinstance(exc, meta.RateLimited)
        assert exc.retry_after >= 1

    def test_a_permission_error_says_permission_rather_than_credential(self):
        exc = meta._error_from(http_error(403, {"error": {"code": 200, "message": "no perm"}}))
        assert isinstance(exc, connectors.ConnectorError)
        assert not isinstance(exc, meta.TokenExpired)
        assert "permission" in str(exc).lower()

    def test_the_trace_id_survives_into_the_message(self):
        """The only identifier Meta's support will ask for. An operator who has to reproduce the
        failure to get it has already lost it."""
        exc = meta._error_from(http_error(
            400, {"error": {"code": 100, "message": "bad", "fbtrace_id": "AbCd123"}}))
        assert "AbCd123" in str(exc)

    def test_a_404_mentions_the_threads_host_as_a_cause(self):
        """Because sending a Threads call to the Graph host is exactly what produces this."""
        exc = meta._error_from(http_error(404, {"error": {"code": 803, "message": "gone"}}))
        assert "graph.threads.net" in str(exc)


# ---------------------------------------------------------------------------------------------
# switches
# ---------------------------------------------------------------------------------------------

class TestSwitches:
    @pytest.mark.parametrize("module,flag", [
        (facebook, "FACEBOOK_ENABLED"),
        (threads, "THREADS_ENABLED"),
        (instagram, "INSTAGRAM_ENABLED"),
    ])
    def test_each_platform_is_off_unless_switched_on(self, module, flag, monkeypatch):
        monkeypatch.setenv(flag, "false")
        assert module.enabled() is False
        assert module.mode() == "disabled"
        assert module.readiness().ok is False

    @pytest.mark.parametrize("module", [facebook, threads, instagram])
    def test_a_disabled_platform_refuses_to_publish_without_calling_out(
            self, module, monkeypatch):
        monkeypatch.setenv("FACEBOOK_ENABLED", "false")
        monkeypatch.setenv("THREADS_ENABLED", "false")
        monkeypatch.setenv("INSTAGRAM_ENABLED", "false")
        called = FakeMeta()
        monkeypatch.setattr(meta, "request", called)
        result = module.publish({"id": 1, "org_id": 1, "platform": module.PROVIDER.key}, None)
        assert "switched off" in result["error"]
        assert called.calls == []


# ---------------------------------------------------------------------------------------------
# Facebook
# ---------------------------------------------------------------------------------------------

class TestFacebook:
    def test_a_text_post_is_one_call_to_feed(self, manager, monkeypatch):
        dest = make_destination(manager, platform="facebook", external="55501",
                                name="VyomQuant Page")
        target = approved_target(manager, dest, "facebook")
        fake = FakeMeta({"id": "55501_777"})
        monkeypatch.setattr(meta, "request", fake)

        result = facebook.publish(target, dest)

        assert result["external_post_id"] == "55501_777"
        assert len(fake.calls) == 1
        assert fake.calls[0]["url"].endswith("/55501/feed")
        assert fake.calls[0]["form"]["message"] == CLEAN

    def test_the_token_never_appears_in_a_url(self, manager, monkeypatch):
        """It goes in an Authorization header, so it cannot reach an access log or a proxy."""
        dest = make_destination(manager, platform="facebook", external="55501", name="Page",
                                secret="super-secret-token")
        target = approved_target(manager, dest, "facebook")
        fake = FakeMeta({"id": "55501_777"})
        monkeypatch.setattr(meta, "request", fake)

        facebook.publish(target, dest)

        assert fake.calls[0]["token"] == "super-secret-token"
        assert "super-secret-token" not in fake.calls[0]["url"]
        assert "access_token" not in fake.calls[0]["url"]

    def test_no_post_id_is_a_failure_rather_than_a_claimed_publication(
            self, manager, monkeypatch):
        dest = make_destination(manager, platform="facebook", external="55501", name="Page")
        target = approved_target(manager, dest, "facebook")
        monkeypatch.setattr(meta, "request", FakeMeta({}))

        result = facebook.publish(target, dest)

        assert "cannot be confirmed" in result["error"]
        assert "external_post_id" not in result

    def test_an_unconfirmed_destination_is_blocked_not_failed(self, manager, monkeypatch):
        dest = make_destination(manager, platform="facebook", external="55501", name="Page")
        q("UPDATE social_destinations SET posting_confirmed_at = NULL WHERE id = %s",
          (dest["id"],))
        dest = social.destination(dest["id"], 1)
        target = approved_target(manager, dest, "facebook")
        fake = FakeMeta({"id": "x"})
        monkeypatch.setattr(meta, "request", fake)

        result = facebook.publish(target, dest)

        assert result.get("blocked") is True
        assert fake.calls == []

    def test_video_is_refused_by_name_rather_than_attempted(self):
        with pytest.raises(connectors.ConnectorError) as caught:
            facebook._call_for("1", "text", {"kind": "video", "filename": "a.mp4"})
        assert "resumable upload" in str(caught.value)


# ---------------------------------------------------------------------------------------------
# Threads
# ---------------------------------------------------------------------------------------------

class TestThreads:
    def test_a_text_post_is_a_text_container_then_a_publish(self, manager, monkeypatch):
        dest = make_destination(manager, platform="threads", external="99001",
                                name="@vyomquant")
        target = approved_target(manager, dest, "threads", body="Short enough for Threads.")
        fake = FakeMeta({"id": "container-1"}, {"id": "post-9"},
                        {"permalink": "https://www.threads.net/p/9"})
        monkeypatch.setattr(meta, "request", fake)

        result = threads.publish(target, dest)

        assert result["external_post_id"] == "post-9"
        assert result["external_url"] == "https://www.threads.net/p/9"
        assert fake.calls[0]["url"].endswith("/99001/threads")
        assert fake.calls[0]["form"]["media_type"] == "TEXT"
        assert fake.calls[1]["url"].endswith("/99001/threads_publish")
        assert fake.calls[1]["form"]["creation_id"] == "container-1"

    def test_the_text_goes_in_the_body_not_the_query_string(self, manager, monkeypatch):
        """Threads rejects post text supplied as a query parameter. This is why `meta.request`
        keeps `params` and `form` as separate arguments."""
        dest = make_destination(manager, platform="threads", external="99001", name="@vq")
        target = approved_target(manager, dest, "threads", body="Body text here.")
        fake = FakeMeta({"id": "c"}, {"id": "p"}, {"permalink": ""})
        monkeypatch.setattr(meta, "request", fake)

        threads.publish(target, dest)

        assert fake.calls[0]["form"]["text"] == "Body text here."
        assert "text" not in fake.calls[0]["params"]

    def test_a_text_post_does_not_wait_for_processing(self, manager, monkeypatch):
        """The 30-second wait is for media Meta has to transcode. Applying it to text would make
        every post take half a minute for nothing."""
        dest = make_destination(manager, platform="threads", external="99001", name="@vq")
        target = approved_target(manager, dest, "threads", body="Text only.")
        monkeypatch.setattr(meta, "request", FakeMeta({"id": "c"}, {"id": "p"}, {}))
        slept = []
        monkeypatch.setattr(threads.time, "sleep", lambda s: slept.append(s))

        threads.publish(target, dest)

        assert slept == []

    def test_a_container_without_an_id_publishes_nothing(self, manager, monkeypatch):
        dest = make_destination(manager, platform="threads", external="99001", name="@vq")
        target = approved_target(manager, dest, "threads", body="Text.")
        fake = FakeMeta({})
        monkeypatch.setattr(meta, "request", fake)

        result = threads.publish(target, dest)

        assert "no container id" in result["error"]
        assert len(fake.calls) == 1          # no publish was attempted

    def test_a_missing_permalink_does_not_turn_a_publish_into_a_failure(
            self, manager, monkeypatch):
        """The post exists and is confirmed. Only its link is missing."""
        dest = make_destination(manager, platform="threads", external="99001", name="@vq")
        target = approved_target(manager, dest, "threads", body="Text.")
        monkeypatch.setattr(meta, "request", FakeMeta(
            {"id": "c"}, {"id": "p-1"}, connectors.ConnectorError("permalink unavailable")))

        result = threads.publish(target, dest)

        assert result["external_post_id"] == "p-1"
        assert result["external_url"] == ""


# ---------------------------------------------------------------------------------------------
# Instagram
# ---------------------------------------------------------------------------------------------

class TestInstagram:
    def test_a_text_only_item_is_refused_by_name(self, manager, monkeypatch):
        """There is no text-only Instagram post. Finding that out from a Meta field error is a
        bad afternoon, so the refusal says it."""
        dest = make_destination(manager, platform="instagram", external="77001", name="@vq")
        target = approved_target(manager, dest, "instagram")
        fake = FakeMeta({"id": "c"})
        monkeypatch.setattr(meta, "request", fake)

        result = instagram.publish(target, dest)

        assert "no text-only post" in result["error"]
        assert fake.calls == []
        assert result.get("blocked") is not True      # permanent, so not a retry candidate

    def test_a_container_stuck_in_error_publishes_nothing(self, manager, monkeypatch):
        dest = make_destination(manager, platform="instagram", external="77001", name="@vq")
        target = approved_target(manager, dest, "instagram")
        monkeypatch.setattr(connectors, "_asset_of",
                            lambda _t: {"id": 5, "kind": "image", "filename": "a.jpg"})
        monkeypatch.setattr(meta, "public_media_url", lambda a, **k: ("https://x/a.jpg", "s3"))
        fake = FakeMeta({"id": "c-1"}, {"status_code": "ERROR", "status": "media unreachable"})
        monkeypatch.setattr(meta, "request", fake)

        result = instagram.publish(target, dest)

        assert "rejected the media" in result["error"]
        assert not any(c["url"].endswith("media_publish") for c in fake.calls)

    def test_it_waits_for_finished_before_publishing(self, manager, monkeypatch):
        dest = make_destination(manager, platform="instagram", external="77001", name="@vq")
        target = approved_target(manager, dest, "instagram")
        monkeypatch.setattr(connectors, "_asset_of",
                            lambda _t: {"id": 5, "kind": "image", "filename": "a.jpg"})
        monkeypatch.setattr(meta, "public_media_url", lambda a, **k: ("https://x/a.jpg", "s3"))
        monkeypatch.setattr(instagram.time, "sleep", lambda _s: None)
        fake = FakeMeta({"id": "c-1"},
                        {"status_code": "IN_PROGRESS"},
                        {"status_code": "FINISHED"},
                        {"id": "media-3"},
                        {"permalink": "https://instagram.com/p/3"})
        monkeypatch.setattr(meta, "request", fake)

        result = instagram.publish(target, dest)

        assert result["external_post_id"] == "media-3"
        assert fake.calls[-2]["url"].endswith("/77001/media_publish")

    def test_readiness_names_the_missing_public_media_route(self, monkeypatch):
        """A deployment that cannot issue a public URL cannot publish to Instagram at all, and
        that belongs on the dashboard rather than in a failed job."""
        from growth_api.app import storage
        monkeypatch.setattr(storage, "backend", lambda: "local")
        monkeypatch.delenv("GROWTH_SECRET", raising=False)
        ready = instagram.readiness()
        assert ready.ok is False
        assert "GROWTH_SECRET" in ready.detail

    def test_it_never_asks_the_graph_host_for_account_type(self, manager, monkeypatch):
        """`account_type` exists only on the Instagram-login host.

        Asking for it on the Graph host answers "(#100) Tried accessing nonexisting field" and
        fails the whole request, so `verify` reported needs_permission for a healthy credential
        and blamed the account type. Found against a live account.
        """
        dest = make_destination(manager, platform="instagram", external="77001", name="@vq")
        fake = FakeMeta({"id": "77001", "username": "vq", "media_count": 3,
                         "followers_count": 793})
        monkeypatch.setattr(meta, "request", fake)

        verdict = instagram.verify(dest)

        assert verdict.status == "active"
        assert "account_type" not in fake.calls[0]["params"]["fields"]
        assert "793 followers" in verdict.detail

    def test_it_does_ask_the_instagram_login_host_for_account_type(self, manager, monkeypatch):
        """On that host the field exists, and it is the only place the type can be checked."""
        monkeypatch.setenv("INSTAGRAM_GRAPH_HOST", "https://graph.instagram.com")
        dest = make_destination(manager, platform="instagram", external="77001", name="@vq")
        fake = FakeMeta({"id": "77001", "username": "vq", "account_type": "BUSINESS"})
        monkeypatch.setattr(meta, "request", fake)

        verdict = instagram.verify(dest)

        assert verdict.status == "active"
        assert "account_type" in fake.calls[0]["params"]["fields"]

    def test_a_personal_account_is_reported_as_needing_a_switch(self, manager, monkeypatch):
        monkeypatch.setenv("INSTAGRAM_GRAPH_HOST", "https://graph.instagram.com")
        dest = make_destination(manager, platform="instagram", external="77001", name="@vq")
        monkeypatch.setattr(meta, "request", FakeMeta(
            {"id": "77001", "username": "vq", "account_type": "PERSONAL"}))

        verdict = instagram.verify(dest)

        assert verdict.status == "needs_permission"
        assert "Business or Creator" in verdict.detail


# ---------------------------------------------------------------------------------------------
# a token for the wrong identity
# ---------------------------------------------------------------------------------------------

class TestIdentityMismatch:
    """Each provider compares the id the platform reports against the id the destination names.

    Without this check a mis-stored token publishes to the wrong account and reports success,
    which is the one failure mode nobody notices until somebody reads the wrong feed.
    """

    def test_facebook_refuses_a_token_for_another_page(self, manager, monkeypatch):
        dest = make_destination(manager, platform="facebook", external="55501", name="Page")
        monkeypatch.setattr(meta, "request", FakeMeta({"id": "99999", "name": "Other"}))
        verdict = facebook.verify(dest)
        assert verdict.status == "needs_permission"
        assert "99999" in verdict.detail

    def test_threads_refuses_a_token_for_another_profile(self, manager, monkeypatch):
        dest = make_destination(manager, platform="threads", external="99001", name="@vq")
        monkeypatch.setattr(meta, "request", FakeMeta({"id": "12345", "username": "other"}))
        verdict = threads.verify(dest)
        assert verdict.status == "needs_permission"
        assert "12345" in verdict.detail

    def test_a_dead_token_is_revoked_rather_than_needing_permission(self, manager, monkeypatch):
        dest = make_destination(manager, platform="facebook", external="55501", name="Page")
        monkeypatch.setattr(meta, "request",
                            FakeMeta(meta.TokenExpired("token is dead, reconnect")))
        verdict = facebook.verify(dest)
        assert verdict.status == "revoked"


# ---------------------------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------------------------

class TestRegistration:
    def test_all_three_appear_in_providers_even_when_switched_off(self, monkeypatch):
        """PROVIDERS always holds every provider so the dashboard can explain a disabled one."""
        for name in ("FACEBOOK_ENABLED", "THREADS_ENABLED", "INSTAGRAM_ENABLED"):
            monkeypatch.setenv(name, "false")
        social.register()
        for key in ("facebook", "threads", "instagram"):
            assert key in social.PROVIDERS

    def test_a_switched_off_platform_stays_out_of_the_publishing_registry(self, monkeypatch):
        for name in ("FACEBOOK_ENABLED", "THREADS_ENABLED", "INSTAGRAM_ENABLED"):
            monkeypatch.setenv(name, "false")
        social.register()
        for key in ("facebook", "threads", "instagram"):
            assert key not in publishing.CONNECTORS

    def test_every_meta_platform_has_a_media_spec(self):
        """`connectors._text_of` reads the limit from here, and `create_item` trims to it. A
        provider without a spec would publish untrimmed text."""
        from growth_api.app import media
        for key in ("facebook", "threads", "instagram"):
            assert key in media.PLATFORM_SPECS
            assert media.PLATFORM_SPECS[key].text_limit

    def test_meta_surfaces_count_as_owned_channels(self):
        """Your own Page and your own Instagram are not somebody else's community, so one
        announcement may reach several of them."""
        for key in ("facebook", "instagram", "threads"):
            assert key in social.OWNED_CHANNEL_PLATFORMS
            assert social.restricts_cross_posting(key) is False
