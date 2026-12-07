"""Comments inbox, plugs, webhooks, the public API, client workspaces and the Reddit fan-out cap.

No platform is called: every network edge (engage's per-platform functions, the webhook POST,
DNS for the webhook URL check) is replaced. What is asserted is this application's own
behaviour: what gets stored, what fires once, what is refused, and that one workspace never
sees another's data.
"""
import os
import secrets
import socket

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import (auth, connectors, main, publicapi, publishing, social,  # noqa: E402
                            webhooks, workspaces)
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import engage, inbox, plugs, reddit  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate
    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE webhook_deliveries, webhook_endpoints, webhook_cursors, api_keys,
          social_plug_runs, social_plugs, social_comments, social_post_metrics,
          social_account_health, social_platform_post_data, social_approvals,
          social_platform_targets, social_destinations, social_content_items, social_accounts,
          video_projects, media_variants, media_assets,
          org_memberships, jobs, notifications, audit_log, users RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    # Any webhook host resolves to a public address unless a test says otherwise.
    fake_dns(monkeypatch, "93.184.216.34")
    yield
    auth.CURRENT_USER.set(None)


def fake_dns(monkeypatch, ip):
    """Make webhook URL checks resolve every host to `ip`, without touching the real socket
    module (the database driver needs it)."""
    import types
    fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
    fake = types.SimpleNamespace(gaierror=socket.gaierror, SOCK_STREAM=socket.SOCK_STREAM,
                                 getaddrinfo=lambda *a, **k: [(fam, 1, 6, "", (ip, 443))])
    monkeypatch.setattr(webhooks, "socket", fake)


def user(email, role="manager", org_id=1):
    u = one("""INSERT INTO users (email, name, role, org_id, password_hash)
               VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
            (email, email.split("@")[0], role, org_id))
    q("INSERT INTO org_memberships (user_id, org_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
      (u["id"], org_id))
    return u


def new_org(name="Client Co", slug="client-co"):
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING id",
               (name, slug))["id"]


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    c = TestClient(main.app)
    c.cookies.set(auth.SESSION_COOKIE, token)
    return c


@pytest.fixture
def manager():
    u = user("mgr@vyomquant.in", "manager")
    auth.CURRENT_USER.set(u)
    return u


def destination(platform="x", org_id=1, external="vq"):
    acct = one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name)
                  VALUES (%s,%s,%s,'VQ') RETURNING *""", (org_id, platform, external))
    dest = social.create_destination(
        org_id=org_id, account_id=acct["id"], platform=platform,
        external_destination_id=external, destination_name=f"{platform}:{external}",
        connection_mode="api")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    return social.destination(dest["id"], org_id)


def published(creator, dest, *, org_id=1, post_id="1001", age_hours=2):
    item = publishing.create_item(org_id=org_id, creator={**creator, "org_id": org_id},
                                  title="Launch note", body=CLEAN, platforms=[dest["platform"]])
    target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'published',
                published_at = now() - make_interval(hours => %s), external_post_id = %s
          WHERE id = %s""",
      (dest["id"], dest["social_account_id"], age_hours, post_id, target["id"]))
    target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
    social.record_post(target, sequence=0, provider_post_id=post_id, response_metadata={})
    return target


def metrics(target, values):
    import json
    q("""INSERT INTO social_post_metrics (org_id, target_id, platform, available, metrics)
         VALUES (%s,%s,%s,true,%s)""",
      (target["org_id"], target["id"], target["platform"], json.dumps(values)))


# --------------------------------------------------------------------------------- webhooks

class TestWebhooks:
    def test_signature_round_trip_and_tamper(self):
        body = b'{"event":"post.published"}'
        header = webhooks.sign("whsec_abc", body)
        assert webhooks.verify_signature("whsec_abc", body, header)
        assert not webhooks.verify_signature("whsec_abc", body + b" ", header)
        assert not webhooks.verify_signature("whsec_other", body, header)
        assert not webhooks.verify_signature("whsec_abc", body, webhooks.sign("whsec_abc", body, 1))

    @pytest.mark.parametrize("url", ["http://example.com/h", "https://user:pw@example.com/h",
                                     "ftp://example.com", "https:///nohost"])
    def test_bad_urls_are_refused(self, url):
        with pytest.raises(webhooks.WebhookError):
            webhooks.check_url(url)

    @pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1",
                                    "0.0.0.0", "::1"])
    def test_private_addresses_are_refused(self, monkeypatch, ip):
        fake_dns(monkeypatch, ip)
        with pytest.raises(webhooks.WebhookError):
            webhooks.check_url("https://looks-public.example/hook")

    def test_emit_respects_subscriptions_and_is_idempotent(self, manager):
        all_ep, _ = webhooks.create_endpoint(1, "https://a.example/h", [], manager)
        only_c, _ = webhooks.create_endpoint(1, "https://b.example/h", ["comment.received"],
                                             manager)
        assert webhooks.emit(1, "post.published", "target:1", {}) == 1
        assert webhooks.emit(1, "post.published", "target:1", {}) == 0
        assert webhooks.emit(1, "comment.received", "comment:9", {}) == 2
        rows = q("SELECT endpoint_id, event FROM webhook_deliveries ORDER BY id")
        assert [(r["endpoint_id"], r["event"]) for r in rows] == [
            (all_ep["id"], "post.published"), (all_ep["id"], "comment.received"),
            (only_c["id"], "comment.received")]

    def test_secret_is_encrypted_and_delivery_is_signed(self, manager, monkeypatch):
        ep, secret = webhooks.create_endpoint(1, "https://a.example/h", [], manager)
        raw = one("SELECT secret_ciphertext FROM webhook_endpoints WHERE id = %s", (ep["id"],))
        assert secret not in str(raw["secret_ciphertext"])
        sent = []
        monkeypatch.setattr(webhooks, "_post", lambda url, body, headers: sent.append(
            (url, body, headers)) or 200)
        webhooks.emit(1, "plug.fired", "plug-run:1", {"x": 1})
        d = one("SELECT id FROM webhook_deliveries")
        out = webhooks.deliver_job({"payload": {"delivery_id": d["id"]}, "attempts": 1,
                                    "max_attempts": 8})
        assert out["delivered"]
        url, body, headers = sent[0]
        assert headers["X-VQ-Event"] == "plug.fired"
        assert webhooks.verify_signature(secret, body, headers["X-VQ-Signature"])
        assert one("SELECT status FROM webhook_deliveries")["status"] == "delivered"

    def test_non_2xx_retries_then_fails_on_last_attempt(self, manager, monkeypatch):
        webhooks.create_endpoint(1, "https://a.example/h", [], manager)
        monkeypatch.setattr(webhooks, "_post", lambda *a: 500)
        webhooks.emit(1, "plug.fired", "k", {})
        d = one("SELECT id FROM webhook_deliveries")
        with pytest.raises(RuntimeError):
            webhooks.deliver_job({"payload": {"delivery_id": d["id"]}, "attempts": 1,
                                  "max_attempts": 8})
        assert one("SELECT status FROM webhook_deliveries")["status"] == "pending"
        with pytest.raises(RuntimeError):
            webhooks.deliver_job({"payload": {"delivery_id": d["id"]}, "attempts": 8,
                                  "max_attempts": 8})
        assert one("SELECT status FROM webhook_deliveries")["status"] == "failed"

    def test_sweep_emits_post_published_once(self, manager):
        webhooks.create_endpoint(1, "https://a.example/h", ["post.published"], manager)
        q("UPDATE webhook_cursors SET read_until = now() - interval '1 day'")
        webhooks.sweep_events()   # creates the cursor at "now"; nothing older is replayed
        q("UPDATE webhook_cursors SET read_until = now() - interval '1 hour'")
        published(manager, destination())
        assert webhooks.sweep_events() == 1
        assert webhooks.sweep_events() == 0


# -------------------------------------------------------------------------------- inbox

class TestInbox:
    def test_fetch_stores_new_comments_once_and_emits(self, manager, monkeypatch):
        webhooks.create_endpoint(1, "https://a.example/h", ["comment.received"], manager)
        target = published(manager, destination())
        found = [engage.Comment("c1", "Ann", "Nice write-up"),
                 engage.Comment("c2", "Bob", "Source?", author_handle="@bob")]
        monkeypatch.setattr(engage, "comments", lambda t: found)
        assert inbox.fetch(target["id"]) == 2
        assert inbox.fetch(target["id"]) == 0
        assert inbox.counts(1) == {"new": 2, "open": 2}
        assert one("SELECT count(*) AS n FROM webhook_deliveries")["n"] == 2

    def test_a_platform_error_is_recorded_not_raised(self, manager, monkeypatch):
        target = published(manager, destination())

        def boom(t):
            raise connectors.ConnectorError("X reading needs the Basic tier")
        monkeypatch.setattr(engage, "comments", boom)
        assert inbox.fetch(target["id"]) == 0
        row = one("SELECT comments_error FROM social_platform_targets WHERE id = %s",
                  (target["id"],))
        assert "Basic tier" in row["comments_error"]

    def test_comments_are_scoped_to_the_workspace(self, manager, monkeypatch):
        other = new_org()
        boss = user("boss@client.co", "owner", other)
        t1 = published(manager, destination())
        t2 = published(boss, destination(org_id=other, external="client"), org_id=other,
                       post_id="2002")
        monkeypatch.setattr(engage, "comments", lambda t: [engage.Comment(f"c{t['id']}", "A", "hi")])
        inbox.fetch(t1["id"])
        inbox.fetch(t2["id"])
        assert {c["target_id"] for c in inbox.list_comments(1)} == {t1["id"]}
        assert {c["target_id"] for c in inbox.list_comments(other)} == {t2["id"]}
        theirs = inbox.list_comments(other)[0]
        with pytest.raises(connectors.ConnectorError):
            inbox.reply(1, theirs["id"], "hello", manager["id"])

    def test_reply_marks_replied(self, manager, monkeypatch):
        target = published(manager, destination())
        monkeypatch.setattr(engage, "comments", lambda t: [engage.Comment("c1", "Ann", "Q?")])
        inbox.fetch(target["id"])
        sent = []
        monkeypatch.setitem(engage.REPLIERS, "x",
                            lambda t, text, parent: sent.append((text, parent)) or {"id": "r1"})
        c = inbox.list_comments(1)[0]
        inbox.reply(1, c["id"], "Thanks, here it is.", manager["id"])
        assert sent[0][0].startswith("Thanks, here it is.") and sent[0][1] == "c1"
        assert inbox.get(1, c["id"])["status"] == "replied"

    def test_reply_passes_the_compliance_gate(self, manager, monkeypatch):
        target = published(manager, destination())
        sent = []
        monkeypatch.setitem(engage.REPLIERS, "x", lambda *a: sent.append(a) or {"id": "r"})
        with pytest.raises(connectors.ConnectorError, match="compliance"):
            engage.reply(target, "Guaranteed returns, risk free!")
        assert sent == []

    def test_inbox_page_renders(self, manager, monkeypatch):
        target = published(manager, destination())
        monkeypatch.setattr(engage, "comments", lambda t: [engage.Comment("c1", "Ann", "<b>hi</b>")])
        inbox.fetch(target["id"])
        r = client_for(manager).get("/admin/social/inbox")
        assert r.status_code == 200
        assert "&lt;b&gt;hi&lt;/b&gt;" in r.text and "<b>hi</b>" not in r.text


# -------------------------------------------------------------------------------- plugs

class TestPlugs:
    def test_validation(self, manager):
        with pytest.raises(ValueError):
            plugs.create(1, manager, name="", platform="x", metric="likes", threshold=0,
                         action="repost")
        with pytest.raises(ValueError):
            plugs.create(1, manager, name="", platform="x", metric="likes", threshold=5,
                         action="reply")
        with pytest.raises(ValueError):
            plugs.create(1, manager, name="", platform="facebook", metric="likes",
                         threshold=5, action="repost")
        with pytest.raises(ValueError, match="owner"):
            plugs.create(1, manager, name="", platform="", metric="likes", threshold=5,
                         action="crosspost", destination_ids=[destination()["id"]],
                         auto_approve=True)
        other = new_org()
        with pytest.raises(ValueError, match="workspace"):
            plugs.create(1, manager, name="", platform="", metric="likes", threshold=5,
                         action="crosspost",
                         destination_ids=[destination(org_id=other, external="c")["id"]])

    def test_fires_once_when_the_threshold_is_crossed(self, manager, monkeypatch):
        plug = plugs.create(1, manager, name="boost", platform="x", metric="likes",
                            threshold=50, action="repost")
        target = published(manager, destination())
        metrics(target, {"like_count": 10})
        assert plugs.sweep_plugs() == 0
        metrics(target, {"like_count": 75})
        assert plugs.sweep_plugs() == 1
        assert plugs.sweep_plugs() == 0
        reposted = []
        monkeypatch.setitem(engage.REPOSTERS, "x", lambda t: reposted.append(t["id"]) or {})
        run = one("SELECT id FROM social_plug_runs WHERE plug_id = %s", (plug["id"],))
        assert plugs.fire(run["id"]) == "reposted"
        assert reposted == [target["id"]]
        assert plugs.fire(run["id"]) == "nothing to do"

    def test_a_failure_is_recorded_on_the_run(self, manager, monkeypatch):
        plugs.create(1, manager, name="r", platform="x", metric="likes", threshold=1,
                     action="reply", reply_text="More here")
        metrics(published(manager, destination()), {"like_count": 3})
        plugs.sweep_plugs()

        def down(*a):
            raise connectors.ConnectorError("X is down")
        monkeypatch.setitem(engage.REPLIERS, "x", down)
        run = one("SELECT id FROM social_plug_runs")
        assert plugs.fire(run["id"]).startswith("failed")
        assert one("SELECT status FROM social_plug_runs")["status"] == "failed"

    def test_crosspost_creates_an_item_waiting_for_review(self, manager):
        target_dest = destination("bluesky", external="bsky")
        plug = plugs.create(1, manager, name="cx", platform="x", metric="likes", threshold=1,
                            action="crosspost", destination_ids=[target_dest["id"]])
        metrics(published(manager, destination()), {"like_count": 3})
        plugs.sweep_plugs()
        run = one("SELECT id FROM social_plug_runs WHERE plug_id = %s", (plug["id"],))
        assert "created" in plugs.fire(run["id"])
        new = one("SELECT * FROM social_content_items ORDER BY id DESC LIMIT 1")
        assert "plug: cx" in new["title"]
        assert new["status"] != "approved"


# ---------------------------------------------------------------------------- public API

class TestPublicApi:
    def api(self, key):
        c = TestClient(main.app)
        c.headers["Authorization"] = f"Bearer {key}"
        return c

    def test_no_key_bad_key_and_revoked_key(self, manager):
        c = TestClient(main.app)
        assert c.get("/api/v1/me").status_code == 401
        assert self.api("vq_nope").get("/api/v1/me").status_code == 401
        row, key = publicapi.create_key(1, manager, "zap", ["read"])
        assert self.api(key).get("/api/v1/me").status_code == 200
        publicapi.revoke_key(1, row["id"])
        assert self.api(key).get("/api/v1/me").status_code == 401

    def test_only_a_hash_is_stored(self, manager):
        row, key = publicapi.create_key(1, manager, "zap", ["read"])
        assert key not in str(one("SELECT * FROM api_keys WHERE id = %s", (row["id"],)))

    def test_scopes(self, manager):
        dest = destination()
        _, read = publicapi.create_key(1, manager, "r", ["read"])
        _, write = publicapi.create_key(1, manager, "w", ["write"])
        post = {"title": "Hi", "body": CLEAN, "destination_ids": [dest["id"]]}
        assert self.api(read).post("/api/v1/posts", json=post).status_code == 403
        r = self.api(write).post("/api/v1/posts", json=post)
        assert r.status_code == 201, r.text
        assert r.json()["status"] != "approved"
        assert self.api(write).post("/api/v1/posts",
                                    json={**post, "approve": True}).status_code == 403

    def test_a_key_never_sees_another_workspace(self, manager):
        other = new_org()
        theirs = destination(org_id=other, external="client")
        mine = destination()
        _, key = publicapi.create_key(1, manager, "w", ["read", "write"])
        ids = {d["id"] for d in self.api(key).get("/api/v1/destinations").json()["data"]}
        assert ids == {mine["id"]}
        r = self.api(key).post("/api/v1/posts", json={"title": "x", "body": CLEAN,
                                                     "destination_ids": [theirs["id"]]})
        assert r.status_code == 400
        boss = user("boss@client.co", "owner", other)
        their_post = published(boss, theirs, org_id=other)
        assert self.api(key).get(f"/api/v1/posts/{their_post['item_id']}").status_code == 404

    def test_a_deactivated_creator_disables_the_key(self, manager):
        _, key = publicapi.create_key(1, manager, "zap", ["read"])
        q("UPDATE users SET active = false WHERE id = %s", (manager["id"],))
        assert self.api(key).get("/api/v1/me").status_code == 401

    def test_developers_page_shows_a_new_key_once(self, manager):
        owner = user("own@vyomquant.in", "owner")
        c = client_for(owner)
        r = c.post("/admin/developers/keys", data={"name": "zap", "scopes": "read"})
        key = r.text.split("vq_", 1)[1].split("<", 1)[0]
        assert len(key) > 20
        assert ("vq_" + key) not in c.get("/admin/developers").text


# ---------------------------------------------------------------------------- workspaces

class TestWorkspaces:
    def test_create_switch_and_isolation(self):
        owner = user("own@vyomquant.in", "owner")
        org = workspaces.create(owner, "Acme Fund")
        assert org["slug"] == "acme-fund"
        assert workspaces.create(owner, "Acme Fund")["slug"] == "acme-fund-2"
        workspaces.switch(owner, org["id"])
        assert one("SELECT org_id FROM users WHERE id = %s", (owner["id"],))["org_id"] == org["id"]
        assert {w["id"] for w in workspaces.memberships(owner["id"])} >= {1, org["id"]}
        workspaces.switch(owner, 1)

    def test_cannot_switch_into_a_workspace_you_are_not_in(self):
        stranger = user("s@vyomquant.in", "editor")
        other = new_org()
        from fastapi import HTTPException
        with pytest.raises(HTTPException):
            workspaces.switch(stranger, other)
        r = client_for(stranger).post(f"/admin/workspaces/{other}/switch",
                                      follow_redirects=False)
        assert r.status_code == 403
        assert one("SELECT org_id FROM users WHERE id = %s", (stranger["id"],))["org_id"] == 1

    def test_invite_joins_the_inviters_current_workspace(self):
        owner = user("own@vyomquant.in", "owner")
        org = workspaces.create(owner, "Client B")
        workspaces.switch(owner, org["id"])
        r = client_for(owner).post("/admin/team", data={"name": "Cli", "email": "c@b.co",
                                                        "role": "viewer"},
                                   follow_redirects=False)
        assert r.status_code == 303
        invited = one("SELECT id, org_id FROM users WHERE email = 'c@b.co'")
        assert invited["org_id"] == org["id"]
        assert not workspaces.is_member(invited["id"], 1)

    def test_page_and_switch_route(self):
        owner = user("own@vyomquant.in", "owner")
        c = client_for(owner)
        r = c.post("/admin/workspaces/new", data={"name": "Brand C", "switch": "1"},
                   follow_redirects=False)
        assert r.status_code == 303
        page = c.get("/admin/workspaces").text
        assert "Brand C" in page and "current" in page


# ---------------------------------------------------------------------------- reddit cap

def test_reddit_fan_out_cap(manager, monkeypatch):
    monkeypatch.setenv("REDDIT_MAX_SUBREDDITS_PER_POST", "2")
    item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                  platforms=["reddit"])
    first = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
    assert reddit.fan_out_block(first) == ""
    for n in range(2):
        d = destination("reddit", external=f"sub{n}")
        q("""INSERT INTO social_platform_targets (org_id, item_id, platform, destination_id,
                                                  status, published_at)
             VALUES (1,%s,'reddit',%s,'published', now())""", (item["id"], d["id"]))
    assert "limit is 2" in reddit.fan_out_block(first)


# ---------------------------------------------------------------------------- communities

def test_x_community_links_are_parsed_and_deduplicated():
    from growth_api.app.social import communities
    found = communities.x_communities_from_text(
        "https://x.com/i/communities/1493446837214187523\n"
        "1493446837214187523\nnot a link\nhttps://twitter.com/i/communities/1600000000000000001")
    assert [c["identifier"] for c in found] == ["1493446837214187523", "1600000000000000001"]


def test_communities_page_renders_without_loading_anything(manager):
    r = client_for(manager).get("/admin/social/communities")
    assert r.status_code == 200
    assert "Load my subreddits" in r.text and "X Communities" in r.text


def test_plugs_and_developers_pages_render():
    owner = user("own@vyomquant.in", "owner")
    c = client_for(owner)
    assert c.get("/admin/social/plugs").status_code == 200
    assert c.get("/admin/developers").status_code == 200


# ------------------------------------------------------------------ video -> Review inbox

def _finished_video(owner):
    asset = one("""INSERT INTO media_assets (org_id, kind, origin, storage_key, filename, mime,
                                             bytes, sha256)
                   VALUES (1,'video','generated','k/short.mp4','short.mp4','video/mp4',10,
                           repeat('a', 64))
                   RETURNING id""")
    return one("""INSERT INTO video_projects (org_id, title, topic, pillar, stage, status,
                                              artefacts, short_asset_ids, created_by)
                  VALUES (1,'Sizing','Sizing','educational','review','awaiting_review',
                          '{"seo": {"title": "Position sizing", "tags": ["risk"]}}', %s, %s)
                  RETURNING *""", ([asset["id"]], owner["id"]))


def test_a_finished_video_can_be_sent_to_review(monkeypatch):
    owner = user("own@vyomquant.in", "owner")
    auth.CURRENT_USER.set(owner)
    dest = destination("telegram", external="chan")
    project = _finished_video(owner)
    c = client_for(owner)
    page = c.get(f"/admin/video/{project['id']}").text
    assert "Send to Review" in page and "Position sizing" in page
    r = c.post(f"/admin/video/{project['id']}/file",
               data={"cut": "short", "title": "Position sizing", "body": CLEAN,
                     "destination_ids": str(dest["id"])}, follow_redirects=False)
    assert r.status_code == 303 and "/admin/publishing/" in r.headers["location"]
    item = one("SELECT * FROM social_content_items ORDER BY id DESC LIMIT 1")
    assert item["status"] != "approved"
    after = one("SELECT status, artefacts FROM video_projects WHERE id = %s", (project["id"],))
    assert after["status"] == "ready"
    assert after["artefacts"]["filed_item_ids"] == [item["id"]]
    assert f"#{item['id']}" in c.get(f"/admin/video/{project['id']}").text


def test_sending_a_video_refuses_another_workspaces_destination():
    owner = user("own@vyomquant.in", "owner")
    auth.CURRENT_USER.set(owner)
    other = new_org()
    theirs = destination("telegram", org_id=other, external="theirs")
    project = _finished_video(owner)
    r = client_for(owner).post(f"/admin/video/{project['id']}/file",
                               data={"cut": "short", "title": "t", "body": CLEAN,
                                     "destination_ids": str(theirs["id"])},
                               follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert one("SELECT count(*) n FROM social_content_items")["n"] == 0
