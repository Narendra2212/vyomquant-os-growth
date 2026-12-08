"""The Postiz relay, against a fake Postiz API.

What is pinned:
- a Postiz destination publishes through Postiz, and only the platform's confirmation counts;
- an unconfirmed post is recorded, re-checked by the sweep, and never sent to Postiz twice;
- a Postiz-side error releases the record so a deliberate retry sends a fresh post;
- a configured native route is untouched, an unconfigured one falls back to Postiz;
- importing channels creates verified, confirmed destinations;
- TikTok and Pinterest exist only as relay platforms and are honest when Postiz is absent.
Nothing here contacts Postiz: `rest.call` is replaced.
"""
from __future__ import annotations

import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import jobs, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import postiz, rest, sweeps  # noqa: E402

from tests.test_social_meta import (CLEAN, approved_target, clean, make_destination,  # noqa: E402,F401
                                    manager, migrated)

CHANNELS = [
    {"id": "ch-x", "identifier": "x", "name": "VyomQuant X", "disabled": False},
    {"id": "ch-tt", "identifier": "tiktok", "name": "VyomQuant TikTok", "disabled": False},
    {"id": "ch-li", "identifier": "linkedin-page", "name": "VyomQuant Page", "disabled": False},
    {"id": "ch-off", "identifier": "pinterest", "name": "Old pins", "disabled": True},
    {"id": "ch-odd", "identifier": "listmonk", "name": "Newsletter", "disabled": False},
]


class FakePostiz:
    def __init__(self, *, state="PUBLISHED", channels=CHANNELS):
        self.state = state
        self.channels = channels
        self.calls = []
        self.created = 0

    def __call__(self, url, *, method="GET", headers=None, json_body=None, data=None,
                 content_type="", label="", timeout=None):
        path = url.split("://", 1)[1].split("/", 1)[1]
        self.calls.append({"path": "/" + path, "method": method, "json": json_body,
                           "headers": headers or {}, "content_type": content_type})
        if path.startswith("public/v1/integrations"):
            return rest.Reply(200, {"data": self.channels})
        if path.startswith("public/v1/upload"):
            return rest.Reply(200, {"path": "https://uploads.postiz.com/abc.jpg"})
        if path.startswith("public/v1/posts") and method == "POST":
            self.created += 1
            return rest.Reply(200, {"data": [{"postId": f"pz-{self.created}",
                                              "integration": "ch-x"}]})
        if path.startswith("public/v1/posts"):
            rows = [{"id": f"pz-{n}", "state": self.state,
                     "releaseURL": "https://x.com/vq/status/99" if self.state == "PUBLISHED"
                     else "", "releaseId": "99" if self.state == "PUBLISHED" else "",
                     "error": "token expired" if self.state == "ERROR" else ""}
                    for n in range(1, self.created + 1)]
            return rest.Reply(200, {"posts": rows})
        return rest.Reply(200, {})


@pytest.fixture(autouse=True)
def postiz_on(monkeypatch):
    monkeypatch.setenv("POSTIZ_API_KEY", "pz-key")
    monkeypatch.setenv("POSTIZ_CONFIRM_SECONDS", "0")
    monkeypatch.delenv("X_PUBLISH_ENABLED", raising=False)
    postiz._CACHE.update(at=0.0, rows=None, error="")
    yield
    postiz._CACHE.update(at=0.0, rows=None, error="")


def target_for(manager, dest, platform, body=CLEAN):
    """An approved target carrying the destination's account, as `create_item` records it."""
    target = approved_target(manager, dest, platform, body=body)
    q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
      (dest["social_account_id"], target["id"]))
    return one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))


def fake(monkeypatch, **kwargs) -> FakePostiz:
    f = FakePostiz(**kwargs)
    monkeypatch.setattr(rest, "call", f)
    return f


def postiz_destination(manager, platform="x", channel="ch-x"):
    dest = make_destination(manager, platform=platform, external=f"postiz:{channel}",
                            name="via postiz")
    q("UPDATE social_destinations SET metadata = %s WHERE id = %s",
      ('{"via": "postiz", "postiz_id": "%s"}' % channel, dest["id"]))
    return social.destination(dest["id"], 1)


# ---------------------------------------------------------------- readiness and routing

def test_relay_platforms_are_registered_and_honest_without_postiz(monkeypatch):
    monkeypatch.delenv("POSTIZ_API_KEY")
    social.register()
    # Without Postiz nothing is wrapped, and the relay-only platforms say how to enable them.
    from growth_api.app.social import x
    assert social.PROVIDERS["x"] is x.PROVIDER
    assert "tiktok" not in publishing.CONNECTORS
    assert "TIKTOK_ENABLED" in social.readiness("tiktok").detail


def test_connected_channels_make_their_platforms_ready(monkeypatch):
    fake(monkeypatch)
    live = social.register()
    assert "tiktok" in live and "x" in live and "linkedin" in live
    assert social.readiness("x").mode == "postiz"
    # A disabled channel is not a route.
    assert "pinterest" not in live


def test_a_configured_native_route_keeps_working(monkeypatch, manager):
    """A native destination keeps its own provider even while Postiz is connected."""
    import dataclasses
    from growth_api.app.social import linkedin
    fake(monkeypatch)
    native_called = []
    stub = dataclasses.replace(
        linkedin.PROVIDER,
        publish=lambda t, d=None: native_called.append(t["id"]) or {"external_post_id": "n1"},
        readiness=lambda: social.Readiness(ok=True, detail="", mode="api"))
    routed = postiz.route(stub)
    dest = make_destination(manager, platform="linkedin", external="urn:li:organization:1",
                            name="native")
    target = approved_target(manager, dest, "linkedin")
    assert routed.publish(target, dest)["external_post_id"] == "n1"
    assert native_called == [target["id"]]
    assert routed.readiness().mode == "api"


def test_an_unconfigured_native_route_falls_back_to_postiz(monkeypatch, manager):
    import dataclasses
    from growth_api.app.social import linkedin
    fake(monkeypatch)
    stub = dataclasses.replace(
        linkedin.PROVIDER, publish=lambda t, d=None: pytest.fail("native must not be called"),
        readiness=lambda: social.Readiness(ok=False, detail="off"))
    routed = postiz.route(stub)
    assert routed.readiness().mode == "postiz"


# ---------------------------------------------------------------- publishing

def test_a_postiz_destination_publishes_and_records_the_platform_url(monkeypatch, manager):
    f = fake(monkeypatch)
    social.register()
    dest = postiz_destination(manager)
    target = target_for(manager, dest, "x")
    out = publishing.publish_target(target["id"])
    assert out == {"published": "x", "post_id": "99"}
    row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
    assert row["status"] == "published" and row["external_url"] == "https://x.com/vq/status/99"
    create = next(c for c in f.calls if c["method"] == "POST")
    assert create["headers"]["Authorization"] == "pz-key"
    post = create["json"]["posts"][0]
    assert post["integration"] == {"id": "ch-x"}
    assert post["value"][0]["content"] == CLEAN
    assert create["json"]["shortLink"] is False


def test_unconfirmed_is_rechecked_by_the_sweep_and_never_sent_twice(monkeypatch, manager):
    f = fake(monkeypatch, state="QUEUE")
    social.register()
    dest = postiz_destination(manager)
    target = target_for(manager, dest, "x")
    out = publishing.publish_target(target["id"])
    assert "still publishing" in out["failed"]
    assert f.created == 1

    f.state = "PUBLISHED"
    sweeps.sweep_unconfirmed()
    job = one("SELECT * FROM jobs WHERE kind = 'social_confirm'")
    assert job is not None
    sweeps.confirm_job(job)
    row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
    assert row["status"] == "published"
    assert f.created == 1, "the sweep must re-check, not re-send"


def test_a_postiz_error_releases_the_record_for_a_fresh_retry(monkeypatch, manager):
    f = fake(monkeypatch, state="ERROR")
    social.register()
    dest = postiz_destination(manager)
    target = target_for(manager, dest, "x")
    out = publishing.publish_target(target["id"])
    assert "token expired" in out["failed"]
    sweeps.sweep_unconfirmed()
    assert one("SELECT * FROM jobs WHERE kind = 'social_confirm'") is None
    assert postiz._pending(target) is None
    assert f.created == 1


def test_tiktok_without_media_is_refused_before_any_post(monkeypatch, manager):
    f = fake(monkeypatch)
    social.register()
    dest = postiz_destination(manager, platform="tiktok", channel="ch-tt")
    target = approved_target(manager, dest, "tiktok", body="caption #trading")
    out = postiz.publish(target, dest)
    assert "needs an image or a video" in out["error"]
    assert f.created == 0


def test_reddit_without_a_subreddit_is_held_not_guessed(monkeypatch, manager):
    fake(monkeypatch)
    dest = postiz_destination(manager, platform="reddit", channel="ch-rd")
    target = approved_target(manager, dest, "reddit")
    out = postiz.publish(target, dest)
    assert out.get("blocked") and "subreddit" in out["error"]


def test_platform_settings_defaults_and_overrides(monkeypatch):
    monkeypatch.setenv("POSTIZ_SETTINGS_JSON", '{"youtube": {"type": "unlisted"}}')
    yt = postiz._settings({"platform": "youtube", "options": {}, "tags": ["algo"]}, None, "T")
    assert yt["type"] == "unlisted" and yt["title"] == "T"
    tt = postiz._settings({"platform": "tiktok", "options": {}}, None, "T")
    assert tt["content_posting_method"] == "DIRECT_POST"
    assert tt["privacy_level"] == "PUBLIC_TO_EVERYONE"


# ---------------------------------------------------------------- import

def test_import_creates_ready_destinations_for_known_channels(monkeypatch, manager):
    fake(monkeypatch)
    social.register()
    done = postiz.import_channels(1, manager)
    assert sorted(d.split(":")[0] for d in done) == ["linkedin", "tiktok", "x"]
    dests = q("SELECT * FROM social_destinations ORDER BY platform")
    assert {d["platform"] for d in dests} == {"linkedin", "tiktok", "x"}
    for d in dests:
        assert d["status"] == "active" and d["posting_confirmed_at"] is not None
        assert social.destination_block(d, promotional=False) == ""
    # Importing again refreshes rather than duplicating.
    postiz.import_channels(1, manager)
    assert one("SELECT count(*) AS n FROM social_destinations")["n"] == 3


def test_a_channel_removed_in_postiz_verifies_as_revoked(monkeypatch, manager):
    fake(monkeypatch)
    social.register()
    postiz.import_channels(1, manager)
    dest = one("SELECT * FROM social_destinations WHERE platform = 'x'")
    fake(monkeypatch, channels=[])
    verdict = social.verify_destination(dest["id"], 1)
    assert verdict.status == "revoked"


def test_postiz_jobs_are_registered():
    jobs.register_handlers() if hasattr(jobs, "register_handlers") else None
    assert "social_confirm" in jobs.HANDLERS
    assert ("social.sweeps", "sweep_unconfirmed") in jobs._SWEEPS


# ---------------------------------------------------------------- the setup page

def test_setup_lists_postiz_channels_and_imports_them(monkeypatch):
    from tests.test_pipeline_setup import client_for
    from tests.test_social_meta import user
    fake(monkeypatch)
    social.register()
    admin = user("pz-admin@vyomquant.in", "owner")
    client = client_for(admin)
    page = client.get("/admin/pipeline/setup").text
    assert "Postiz relay" in page and "VyomQuant TikTok" in page
    assert "Import channels from Postiz" in page
    assert "route: postiz" in page            # TikTok's card reports the live route
    reply = client.post("/admin/pipeline/postiz/import", follow_redirects=False)
    assert reply.status_code == 303 and "Imported+3" in reply.headers["location"]
    assert one("SELECT count(*) AS n FROM social_destinations WHERE status = 'active'")["n"] == 3


def test_a_viewer_cannot_import(monkeypatch):
    from tests.test_pipeline_setup import client_for
    from tests.test_social_meta import user
    fake(monkeypatch)
    viewer = user("pz-viewer@vyomquant.in", "viewer")
    reply = client_for(viewer).post("/admin/pipeline/postiz/import", follow_redirects=False)
    assert reply.status_code in (303, 403)
    assert one("SELECT count(*) AS n FROM social_destinations")["n"] == 0
