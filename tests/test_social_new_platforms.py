"""Bluesky, Mastodon, LinkedIn and Dev.to providers, against a faked HTTP layer.

Pinned here are the failures that produce a *wrong post* rather than an error:
- Bluesky facets are UTF-8 byte offsets, so an emoji before a link must shift them.
- LinkedIn's commentary reserved characters truncate a post unless escaped, and the post id is in
  a response header with an empty body.
- Mastodon posts carry an Idempotency-Key so a retry cannot double-post, and plain http is refused.
- Dev.to refuses an untitled article instead of publishing "Untitled".
Nothing here contacts a platform: `rest.call` is replaced.
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import connectors, publishing, social  # noqa: E402
from growth_api.app.social import bluesky, devto, linkedin, mastodon, rest  # noqa: E402
from growth_api.app.social import meta  # noqa: E402

from tests.test_social_meta import (CLEAN, approved_target, clean, make_destination,  # noqa: E402,F401
                                    manager, migrated)


class FakeRest:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", headers=None, json_body=None, data=None,
                 content_type="", label="", timeout=None):
        self.calls.append({"url": url, "method": method, "headers": headers or {},
                           "json": json_body, "data": data, "content_type": content_type})
        reply = self.replies.pop(0) if self.replies else rest.Reply(200, {})
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture(autouse=True)
def switches(monkeypatch):
    for name in ("BLUESKY_ENABLED", "MASTODON_ENABLED", "LINKEDIN_ENABLED", "DEVTO_ENABLED"):
        monkeypatch.setenv(name, "true")


def fake(monkeypatch, *replies):
    f = FakeRest(*replies)
    monkeypatch.setattr(rest, "call", f)
    return f


# ---------------------------------------------------------------- registry / readiness

def test_all_four_register_and_are_off_by_default(monkeypatch):
    for name in ("BLUESKY_ENABLED", "MASTODON_ENABLED", "LINKEDIN_ENABLED", "DEVTO_ENABLED"):
        monkeypatch.delenv(name)
    live = social.register()
    for key in ("bluesky", "mastodon", "linkedin", "devto"):
        assert key in social.PROVIDERS and key not in live
        assert not social.readiness(key).ok


def test_enabled_platforms_reach_the_dispatcher():
    live = social.register()
    for key in ("bluesky", "mastodon", "linkedin", "devto"):
        assert key in live and key in publishing.CONNECTORS


def test_every_provider_platform_has_recorded_limits():
    from growth_api.app import media
    for key in social.PROVIDERS if social.PROVIDERS else ():
        assert key in media.PLATFORM_SPECS
    social.register()
    for key in social.PROVIDERS:
        assert key in media.PLATFORM_SPECS, key


# ---------------------------------------------------------------- bluesky

def test_bluesky_facets_use_utf8_byte_offsets():
    text = "🚀 read https://vyomquant.in/x now #algo"
    facets = bluesky._facets(text)
    link = next(f for f in facets if f["features"][0]["$type"].endswith("#link"))
    raw = text.encode()
    assert raw[link["index"]["byteStart"]:link["index"]["byteEnd"]] == b"https://vyomquant.in/x"
    tag = next(f for f in facets if f["features"][0]["$type"].endswith("#tag"))
    assert tag["features"][0]["tag"] == "algo"
    # The rocket is 4 bytes in UTF-8 but one character: a character offset would be wrong.
    assert link["index"]["byteStart"] == len("🚀 read ".encode())


def test_bluesky_publish_creates_a_record_and_a_real_url(manager, monkeypatch):
    dest = make_destination(manager, platform="bluesky", external="vq.bsky.social", name="vq",
                            secret="abcd-efgh-ijkl-mnop")
    target = approved_target(manager, dest, "bluesky", body="Plain post https://vyomquant.in")
    f = fake(monkeypatch,
             rest.Reply(200, {"accessJwt": "jwt", "did": "did:plc:abc", "handle": "vq.bsky.social"}),
             rest.Reply(200, {"uri": "at://did:plc:abc/app.bsky.feed.post/3kxyz", "cid": "c"}))
    out = bluesky.publish(target, dest)
    assert out["external_post_id"] == "at://did:plc:abc/app.bsky.feed.post/3kxyz"
    assert out["external_url"] == "https://bsky.app/profile/vq.bsky.social/post/3kxyz"
    login, create = f.calls
    assert login["json"] == {"identifier": "vq.bsky.social", "password": "abcd-efgh-ijkl-mnop"}
    assert create["headers"]["Authorization"] == "Bearer jwt"
    assert create["json"]["record"]["facets"]
    assert "abcd-efgh" not in str(create["json"])


def test_bluesky_refuses_over_300_without_calling(manager, monkeypatch):
    dest = make_destination(manager, platform="bluesky", external="vq.bsky.social", name="vq")
    target = approved_target(manager, dest, "bluesky", body="x" * 20)
    q_ = publishing.q
    q_("UPDATE social_platform_targets SET body = %s WHERE id = %s", ("y" * 301, target["id"]))
    target["body"] = "y" * 301
    f = fake(monkeypatch)
    out = bluesky.publish(target, dest)
    assert "300" in out["error"] and not f.calls


def test_bluesky_bad_password_is_revoked_not_retryable(manager, monkeypatch):
    dest = make_destination(manager, platform="bluesky", external="vq.bsky.social", name="vq")
    fake(monkeypatch, meta.TokenExpired("no"))
    assert bluesky.verify(dest).status == "revoked"


# ---------------------------------------------------------------- mastodon

def test_mastodon_status_is_idempotent_per_target(manager, monkeypatch):
    dest = make_destination(manager, platform="mastodon", external="mastodon.social", name="m")
    target = approved_target(manager, dest, "mastodon", body="Hello fediverse")
    f = fake(monkeypatch, rest.Reply(200, {"id": "111", "url": "https://mastodon.social/@a/111"}))
    out = mastodon.publish(target, dest)
    assert out == {"external_post_id": "111", "external_url": "https://mastodon.social/@a/111",
                   "draft_kind": "internal"}
    call = f.calls[0]
    assert call["url"] == "https://mastodon.social/api/v1/statuses"
    assert call["headers"]["Idempotency-Key"] == f"vq-target-{target['id']}"
    assert b"status=Hello+fediverse" in call["data"]


def test_mastodon_refuses_cleartext_instances():
    with pytest.raises(connectors.ConnectorError):
        mastodon.base_url({"external_destination_id": "http://evil.example"})
    assert mastodon.base_url({"external_destination_id": "fosstodon.org"}) == "https://fosstodon.org"


def test_mastodon_uses_the_instance_limit_recorded_at_verify(manager, monkeypatch):
    dest = make_destination(manager, platform="mastodon", external="m.example", name="m")
    dest["metadata"] = {"max_characters": 10}
    target = approved_target(manager, dest, "mastodon", body="this is longer than ten")
    f = fake(monkeypatch)
    out = mastodon.publish(target, dest)
    assert "10" in out["error"] and not f.calls


# ---------------------------------------------------------------- linkedin

def test_linkedin_escapes_reserved_characters():
    assert linkedin.escape_commentary("Q3_results (final) #1 @x") == r"Q3\_results \(final\) \#1 \@x"


def test_linkedin_reads_the_id_from_the_header(manager, monkeypatch):
    dest = make_destination(manager, platform="linkedin", external="urn:li:person:AbC123",
                            name="me")
    target = approved_target(manager, dest, "linkedin", body="A plain post (really).")
    f = fake(monkeypatch, rest.Reply(201, {}, {"x-restli-id": "urn:li:share:7001"}))
    out = linkedin.publish(target, dest)
    assert out["external_post_id"] == "urn:li:share:7001"
    assert out["external_url"] == "https://www.linkedin.com/feed/update/urn:li:share:7001"
    body = f.calls[0]["json"]
    assert body["author"] == "urn:li:person:AbC123"
    assert body["commentary"] == r"A plain post \(really\)."
    assert f.calls[0]["headers"]["Linkedin-Version"]


def test_linkedin_rejects_a_malformed_author_urn(manager, monkeypatch):
    dest = make_destination(manager, platform="linkedin", external="not-a-urn", name="me")
    target = approved_target(manager, dest, "linkedin", body="hi there")
    f = fake(monkeypatch)
    assert "URN" in linkedin.publish(target, dest)["error"] and not f.calls


def test_linkedin_without_a_post_id_is_not_reported_published(manager, monkeypatch):
    dest = make_destination(manager, platform="linkedin", external="urn:li:person:A1", name="me")
    target = approved_target(manager, dest, "linkedin", body="hello world")
    fake(monkeypatch, rest.Reply(201, {}, {}))
    assert "external_post_id" not in linkedin.publish(target, dest)


def test_linkedin_has_no_fabricated_metrics():
    assert linkedin.PROVIDER.metrics is None


# ---------------------------------------------------------------- devto

def test_devto_posts_markdown_with_tags_and_canonical(manager, monkeypatch):
    dest = make_destination(manager, platform="devto", external="vq", name="vq", secret="key-1")
    target = approved_target(manager, dest, "devto", body="# Heading\n\nBody text here.")
    publishing.q("""UPDATE social_platform_targets SET title = 'My Article', options = %s
                    WHERE id = %s""",
                 ('{"tags": ["Algo Trading", "python", "a", "b", "c"], '
                  '"canonical_url": "https://vyomquant.in/blog/x"}', target["id"]))
    target = publishing.one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
    f = fake(monkeypatch, rest.Reply(201, {"id": 42, "url": "https://dev.to/vq/my-article-1"}))
    out = devto.publish(target, dest)
    assert out["external_post_id"] == "42" and out["external_url"].startswith("https://dev.to/")
    article = f.calls[0]["json"]["article"]
    assert article["title"] == "My Article" and article["published"] is True
    assert article["tags"] == ["algotrading", "python", "a", "b"]
    assert article["canonical_url"] == "https://vyomquant.in/blog/x"
    assert f.calls[0]["headers"]["api-key"] == "key-1"


def test_devto_refuses_an_untitled_article(manager, monkeypatch):
    dest = make_destination(manager, platform="devto", external="vq", name="vq", secret="k")
    target = approved_target(manager, dest, "devto", body="Some body")
    target["title"] = ""
    f = fake(monkeypatch)
    assert "title" in devto.publish(target, dest)["error"] and not f.calls


def test_devto_key_for_another_account_needs_permission(manager, monkeypatch):
    dest = make_destination(manager, platform="devto", external="vq", name="vq", secret="k")
    fake(monkeypatch, rest.Reply(200, {"username": "someoneelse"}))
    v = devto.verify(dest)
    assert v.status == "needs_permission" and "someoneelse" in v.detail


# ---------------------------------------------------------------- shared http

def test_rest_maps_status_codes_to_the_shared_exception_types(monkeypatch):
    import io
    import urllib.error

    def boom(code, headers=None):
        def opener(request, timeout=0):
            raise urllib.error.HTTPError(request.full_url, code, "x", headers or {}, io.BytesIO(b"{}"))
        return opener

    monkeypatch.setattr(rest.urllib.request, "urlopen", boom(401))
    with pytest.raises(meta.TokenExpired):
        rest.call("https://x.example/", label="T")
    monkeypatch.setattr(rest.urllib.request, "urlopen", boom(429, {"Retry-After": "42"}))
    with pytest.raises(meta.RateLimited) as exc:
        rest.call("https://x.example/", label="T")
    assert exc.value.retry_after == 42
