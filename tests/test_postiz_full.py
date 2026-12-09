"""Postiz as the one posting route: every Postiz platform, communities inside a channel, and the
switch that sends every approved post through Postiz. Against a fake Postiz; nothing leaves."""
from __future__ import annotations

import secrets

import pytest

from tests.test_social_meta import (CLEAN, approved_target, clean, make_destination,  # noqa: F401
                                    manager, migrated, user)
from tests.test_social_postiz import FakePostiz, postiz_on  # noqa: F401

from growth_api.app import auth, llm, main, media, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import postiz, rest  # noqa: E402


CHANNELS = [
    {"id": "ch-rd", "identifier": "reddit", "name": "VQ Reddit", "disabled": False},
    {"id": "ch-dc", "identifier": "discord", "name": "VQ Discord", "disabled": False},
    {"id": "ch-sk", "identifier": "skool", "name": "VQ Skool", "disabled": False},
    {"id": "ch-x", "identifier": "x", "name": "VQ X", "disabled": False},
    {"id": "ch-tg", "identifier": "telegram", "name": "VQ Telegram", "disabled": False},
    {"id": "ch-gmb", "identifier": "gmb", "name": "VQ Business", "disabled": False},
    {"id": "ch-fc", "identifier": "wrapcast", "name": "VQ Farcaster", "disabled": False},
]


class Fake(FakePostiz):
    def __call__(self, url, *, method="GET", headers=None, json_body=None, data=None,
                 content_type="", label="", timeout=None):
        if "integration-trigger" in url:
            self.calls.append({"path": url, "method": method, "json": json_body})
            m = (json_body or {}).get("methodName")
            if m == "subreddits":
                return rest.Reply(200, {"output": [{"id": "t5_1", "title": "algotrading",
                                                    "url": "/r/algotrading"}]})
            if m == "channels":
                return rest.Reply(200, {"output": [{"id": "123", "name": "announcements"}]})
            if m == "groups":
                return rest.Reply(200, {"output": [{"id": "g1", "name": "Quant Club"}]})
            if m == "label":
                return rest.Reply(200, {"output": [{"id": "none", "name": "Default Label"}]})
            return rest.Reply(200, {"output": []})
        return super().__call__(url, method=method, headers=headers, json_body=json_body,
                                data=data, content_type=content_type, label=label,
                                timeout=timeout)


@pytest.fixture
def fake(monkeypatch):
    f = Fake(channels=CHANNELS)
    monkeypatch.setattr(rest, "call", f)
    return f


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    from fastapi.testclient import TestClient
    c = TestClient(main.app)
    c.cookies.set(auth.SESSION_COOKIE, token)
    return c


def test_every_postiz_platform_has_a_spec_a_style_and_a_provider(fake, manager):
    social.register()
    for key in postiz.POSTIZ_ONLY:
        assert key in media.PLATFORM_SPECS, key
        assert key in llm.PLATFORM_SPECS, key
        assert key in social.PROVIDERS, key
    assert social.readiness("gmb").ok
    assert not social.readiness("tumblr").ok  # no tumblr channel in this Postiz
    done = postiz.import_channels(1, manager)
    assert {d.split(":")[0] for d in done} == {"reddit", "discord", "skool", "x", "telegram",
                                               "gmb", "farcaster"}


def test_reddit_and_discord_communities_become_destinations(fake, manager):
    social.register()
    postiz.import_channels(1, manager)
    assert postiz.community_options("ch-rd", "reddit", word="algo") == [
        {"id": "t5_1", "name": "algotrading"}]
    sub = postiz.add_community(1, manager, "ch-rd", community_id="t5_1",
                               community_name="algotrading", promotional_allowed=False)
    assert sub["destination_type"] == "subreddit" and sub["status"] == "active"
    assert sub["min_hours_between_posts"] == 24
    value = sub["metadata"]["postiz_settings"]["subreddit"][0]["value"]
    assert value["subreddit"] == "/r/algotrading" and value["title"] == "{title}"
    # Somebody else's community: promotional posts are held until the rules say yes.
    assert "promotional" in social.destination_block(sub, promotional=True)

    chan = postiz.add_community(1, manager, "ch-dc", community_id="123",
                                community_name="announcements", promotional_allowed=True)
    assert chan["metadata"]["postiz_settings"] == {"channel": "123"}
    assert social.destination_block(chan, promotional=True) == ""


def test_a_community_post_carries_its_settings_and_title(fake, monkeypatch, manager):
    monkeypatch.setenv("POSTIZ_ROUTE_ALL", "true")
    social.register()
    postiz.import_channels(1, manager)
    dest = postiz.add_community(1, manager, "ch-dc", community_id="123",
                                community_name="announcements", promotional_allowed=True)
    target = approved_target(manager, dest, "discord", body=CLEAN)
    q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
      (dest["social_account_id"], target["id"]))
    out = publishing.CONNECTORS["discord"](one("SELECT * FROM social_platform_targets "
                                               "WHERE id = %s", (target["id"],)))
    sent = [c for c in fake.calls if c["path"].endswith("/public/v1/posts") and c["method"] == "POST"]
    assert sent and sent[-1]["json"]["posts"][0]["integration"] == {"id": "ch-dc"}
    assert sent[-1]["json"]["posts"][0]["settings"]["channel"] == "123"
    assert not out.get("error"), out


def test_two_level_and_manual_communities(fake, manager):
    social.register()
    postiz.import_channels(1, manager)
    assert postiz.community_options("ch-sk", "skool")[0]["name"] == "Quant Club"
    assert postiz.community_options("ch-sk", "skool", parent="g1")[0]["id"] == "none"
    with pytest.raises(ValueError):
        postiz.add_community(1, manager, "ch-sk", community_id="g1", community_name="Quant Club")
    grp = postiz.add_community(1, manager, "ch-sk", community_id="g1", community_name="Quant Club",
                               second_id="none", second_name="Default Label",
                               promotional_allowed=True)
    assert grp["metadata"]["postiz_settings"] == {"group": "g1", "label": "none",
                                                  "title": "{title}"}
    with pytest.raises(ValueError):
        postiz.add_community(1, manager, "ch-x", community_id="https://example.com/x",
                             community_name="bad")
    xc = postiz.add_community(1, manager, "ch-x",
                              community_id="https://x.com/i/communities/1493446837214187523",
                              community_name="Algo Traders", promotional_allowed=True)
    assert xc["metadata"]["postiz_settings"]["community"].endswith("1493446837214187523")


def test_route_all_sends_a_native_destination_through_postiz(fake, monkeypatch, manager):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "1:x")
    social.register()
    native = make_destination(manager, platform="telegram", external="@vq", name="VQ")
    assert postiz.route_all() is False
    monkeypatch.setenv("POSTIZ_ROUTE_ALL", "true")
    social.register()
    target = approved_target(manager, native, "telegram", body=CLEAN)
    publishing.CONNECTORS["telegram"](one("SELECT * FROM social_platform_targets WHERE id = %s",
                                          (target["id"],)))
    sent = [c for c in fake.calls if c["path"].endswith("/public/v1/posts") and c["method"] == "POST"]
    assert sent and sent[-1]["json"]["posts"][0]["integration"] == {"id": "ch-tg"}


def test_postiz_page_lists_channels_and_picks_communities(fake, manager):
    social.register()
    postiz.import_channels(1, manager)
    admin = user("postiz-admin@vyomquant.in", "admin")
    auth.CURRENT_USER.set(admin)
    c = client_for(admin)
    page = c.get("/admin/postiz").text
    for name in ("VQ Reddit", "VQ Discord", "VQ Skool", "VQ X"):
        assert name in page
    page = c.get("/admin/postiz?channel=ch-rd&word=algo").text
    assert "algotrading" in page
