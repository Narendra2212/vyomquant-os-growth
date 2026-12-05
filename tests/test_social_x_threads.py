"""X thread publishing: splitting, ordering, cost, resume and partial failure.

No X round trip has been exercised against the live platform, because that needs a paid
credential this repository does not have. What is verified here is everything that can be without
one, and the four properties that would cost real money or real credibility to get wrong:

**The cost gate sees the whole thread.** A five-post thread is estimated as five posts before the
first one is sent. Estimating one and sending five is how an application overruns a budget while
believing it checked.

**A retry never repeats a post.** The resume path walks sequence numbers and sends only the
missing ones, which is enforced by the unique index on `(target_id, sequence)` rather than by the
loop's care.

**A partial thread is not a publication.** Post three of five failing leaves the target `failed`
with the earlier posts recorded, because a target marked `published` is one nobody will retry.

**Approved text is never edited.** No numbering is added, nothing is truncated, and an
over-length explicit part is refused rather than re-split.
"""
import json
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, connectors, creative, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import x  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="

CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_account_health, social_platform_post_data, social_approvals,
          social_platform_targets, social_destinations, social_content_items, social_accounts,
          media_variants, media_assets, jobs, notifications, audit_log, users
          RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("X_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("X_CLIENT_ID", "cid")
    monkeypatch.setenv("X_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("X_REFRESH_TOKEN", "rtoken")
    monkeypatch.setenv("X_USD_PER_POST", "0.01")
    monkeypatch.delenv("X_COMMUNITY_ID", raising=False)
    monkeypatch.delenv("X_MAX_THREAD_POSTS", raising=False)
    monkeypatch.delenv("X_USD_PER_POST_WITH_LINK", raising=False)
    # The token exchange is not what these tests are about, and letting it reach the network
    # would make the suite depend on X being up.
    monkeypatch.setattr(connectors, "_x_token", lambda org_id=None: "access-token")
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user(email="mgr@vyomquant.in", role="manager"):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,1,'x') RETURNING id, email, name, role, org_id""",
              (email, email.split("@")[0], role))
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def manager():
    return user()


def account(external_id="vyomquant_algo"):
    return one("""INSERT INTO social_accounts (org_id, platform, external_id, display_name)
                  VALUES (1,'x',%s,'VyomQuant Algo') RETURNING *""", (external_id,))


def destination(acct, name="@vyomquant_algo"):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="x",
        external_destination_id="vyomquant_algo", destination_name=name, connection_mode="api")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def approved_target(manager, dest, body=CLEAN, asset_id=None):
    item = publishing.create_item(org_id=1, creator=manager, title="Thread", body=body,
                                  platforms=["x"], asset_id=asset_id)
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'approved', body = %s
          WHERE item_id = %s""", (dest["id"], dest["social_account_id"], body, item["id"]))
    return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))


def _decode(data):
    """Best-effort view of a request body, whatever encoding it used.

    The posts endpoint takes JSON and the media upload takes urlencoded form fields and
    multipart, so a fake that assumed one shape could not see the other two. Multipart returns
    an empty dict on purpose: the assertions about chunks count calls rather than inspect bytes.
    """
    if not data:
        return {}
    try:
        return json.loads(data.decode())
    except (UnicodeDecodeError, ValueError):
        pass
    try:
        import urllib.parse
        return dict(urllib.parse.parse_qsl(data.decode()))
    except (UnicodeDecodeError, ValueError):
        return {}


class XApi:
    """Scripted replies for `connectors._json_request`, recording every payload sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", data=None, headers=None, timeout=30,
                 platform="platform"):
        self.calls.append({"url": url, "method": method, "payload": _decode(data)})
        reply = self.replies.pop(0) if self.replies else {"data": {"id": "auto"}}
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def texts(self):
        return [c["payload"].get("text") for c in self.calls]

    @property
    def replies_to(self):
        return [(c["payload"].get("reply") or {}).get("in_reply_to_tweet_id")
                for c in self.calls]


def post(post_id):
    return {"data": {"id": str(post_id)}}


@pytest.fixture
def api(monkeypatch):
    def install(*replies):
        fake = XApi(*replies)
        monkeypatch.setattr(connectors, "_json_request", fake)
        return fake
    return install


@pytest.fixture(autouse=True)
def money(monkeypatch):
    """Budget always allows; spend is recorded into a list so it can be asserted on."""
    recorded = []
    monkeypatch.setattr(creative, "budget_refusal", lambda *a, **k: "")
    monkeypatch.setattr(creative, "record_usage", lambda **kw: recorded.append(kw))
    return recorded


# =============================================================================================
# splitting
# =============================================================================================

class TestSplit:
    def test_short_text_is_one_post(self):
        assert x.split_thread("A short thought.") == ["A short thought."]

    def test_empty_text_is_no_posts(self):
        assert x.split_thread("   ") == []

    def test_an_explicit_marker_is_respected_exactly(self):
        assert x.split_thread("first\n---\nsecond\n-----\nthird") == \
            ["first", "second", "third"]

    def test_an_explicit_marker_beats_the_auto_splitter(self):
        """The author chose the break; nothing re-packs it."""
        body = "a" * 50 + "\n---\n" + "b" * 50
        assert x.split_thread(body, limit=280) == ["a" * 50, "b" * 50]

    def test_an_over_length_explicit_part_is_refused_not_resplit(self):
        with pytest.raises(x.ThreadTooLong, match="Post 2"):
            x.split_thread("ok\n---\n" + "z" * 300, limit=280)

    def test_paragraphs_are_the_preferred_break(self):
        body = "First paragraph here.\n\nSecond paragraph here."
        assert x.split_thread(body, limit=25) == \
            ["First paragraph here.", "Second paragraph here."]

    def test_sentences_are_the_next_break(self):
        parts = x.split_thread("Alpha beta. Gamma delta. Epsilon zeta.", limit=14)
        assert parts == ["Alpha beta.", "Gamma delta.", "Epsilon zeta."]

    def test_every_part_is_within_the_limit(self):
        parts = x.split_thread(CLEAN * 4, limit=100)
        assert parts
        assert all(len(p) <= 100 for p in parts)

    def test_no_part_is_empty(self):
        assert all(p.strip() for p in x.split_thread(CLEAN * 3, limit=60))

    def test_a_word_longer_than_the_limit_is_cut_rather_than_losing_the_thread(self):
        parts = x.split_thread("see " + "u" * 50, limit=20)
        assert all(len(p) <= 20 for p in parts)
        assert "".join(parts).count("u") == 50

    def test_nothing_is_numbered_or_added(self):
        """Approved text is never edited. '1/5' is content a reviewer did not see."""
        parts = x.split_thread("Alpha beta. Gamma delta.", limit=14)
        assert "".join(p.replace(" ", "") for p in parts) == "Alphabeta.Gammadelta."

    def test_the_order_is_the_authors_order(self):
        parts = x.split_thread("alpha.\n\nbeta.\n\ngamma.", limit=7)
        assert parts == ["alpha.", "beta.", "gamma."]

    def test_short_paragraphs_share_a_post_to_save_a_charge(self):
        """Greedy packing is about money: X bills per post, so two paragraphs that fit, fit.

        An author who wants one paragraph per post uses the explicit '---' marker.
        """
        assert x.split_thread("one.\n\ntwo.\n\nthree.", limit=10) == ["one. two.", "three."]

    def test_a_thread_over_the_ceiling_is_refused(self):
        with pytest.raises(x.ThreadTooLong, match="ceiling"):
            x.split_thread(" ".join(f"sentence number {i}." for i in range(60)), limit=20,
                           cap=5)

    def test_the_ceiling_is_configurable(self, monkeypatch):
        monkeypatch.setenv("X_MAX_THREAD_POSTS", "3")
        assert x.max_posts() == 3

    def test_a_malformed_ceiling_falls_back(self, monkeypatch):
        monkeypatch.setenv("X_MAX_THREAD_POSTS", "many")
        assert x.max_posts() == 25

    def test_the_limit_comes_from_the_platform_spec(self):
        assert x.post_limit() == 280


# =============================================================================================
# readiness and verification
# =============================================================================================

class TestReadiness:
    def test_x_is_ready_when_configured(self):
        assert x.readiness().ok is True
        assert x.mode() == "api-threads"

    def test_a_missing_rate_blocks_publishing(self, monkeypatch):
        """X bills per post, so an unpriced post is refused rather than sent."""
        monkeypatch.delenv("X_USD_PER_POST", raising=False)
        assert x.readiness().ok is False
        assert "X_USD_PER_POST" in x.readiness().detail

    def test_being_switched_off_is_reported(self, monkeypatch):
        monkeypatch.setenv("X_PUBLISH_ENABLED", "false")
        assert x.readiness().ok is False
        assert x.mode() == "disabled"


class TestVerify:
    def test_a_working_credential_reports_its_handle(self, manager, api):
        dest = destination(account())
        api({"data": {"id": "77", "username": "vyomquant_algo"}})
        verdict = x.verify(dest)
        assert verdict.status == "active"
        assert "@vyomquant_algo" in verdict.detail
        assert verdict.metadata["handle"] == "vyomquant_algo"

    def test_a_handle_mismatch_is_refused_loudly(self, manager, api):
        """A mislabelled account is how a technical thread lands on the brand handle."""
        dest = destination(account(), name="@vyomquant")
        api({"data": {"id": "77", "username": "someone_else"}})
        verdict = x.verify(dest)
        assert verdict.status == "needs_permission"
        assert "someone_else" in verdict.detail

    def test_a_rejected_credential_reports_needing_permission(self, manager, api, monkeypatch):
        dest = destination(account())
        monkeypatch.setattr(connectors, "_json_request",
                            lambda *a, **k: (_ for _ in ()).throw(
                                connectors.ConnectorError("X rejected the credential")))
        assert x.verify(dest).status == "needs_permission"

    def test_verification_is_skipped_when_x_is_unconfigured(self, manager, monkeypatch):
        dest = destination(account())
        monkeypatch.delenv("X_USD_PER_POST", raising=False)
        assert x.verify(dest).status == "unverified"


# =============================================================================================
# publishing
# =============================================================================================

class TestSinglePost:
    def test_a_short_body_is_one_post(self, manager, api):
        dest = destination(account())
        fake = api(post("1001"))
        result = x.publish(approved_target(manager, dest), dest)
        assert result["external_post_id"] == "1001"
        assert len(fake.calls) == 1
        assert fake.replies_to == [None]

    def test_the_post_url_is_recorded(self, manager, api):
        dest = destination(account())
        api(post("1001"))
        result = x.publish(approved_target(manager, dest), dest)
        assert result["external_url"] == "https://x.com/i/web/status/1001"

    def test_publishing_is_refused_when_x_is_off(self, manager, monkeypatch, api):
        dest = destination(account())
        monkeypatch.setenv("X_PUBLISH_ENABLED", "false")
        fake = api(post("1001"))
        assert "X_PUBLISH_ENABLED" in x.publish(approved_target(manager, dest), dest)["error"]
        assert fake.calls == []

    def test_an_image_is_uploaded_and_attached(self, manager, api, monkeypatch):
        dest = destination(account())
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,'image','upload','c.jpg','image/jpeg',10,'s','k','{}')
                       RETURNING id""")
        target = approved_target(manager, dest, asset_id=asset["id"])
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (b"jpegbytes", "c.jpg", "image/jpeg"))
        fake = api({"media_id_string": "99"},        # INIT
                   {},                               # APPEND
                   {},                               # FINALIZE, no processing_info
                   post("1001"))
        result = x.publish(target, dest)
        assert result["external_post_id"] == "1001"
        assert fake.calls[-1]["payload"]["media"] == {"media_ids": ["99"]}


class TestMediaUpload:
    def _with_image(self, manager, dest, monkeypatch, kind="image"):
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,%s,'upload','c.bin','application/octet-stream',10,'s','k','{}')
                       RETURNING id""", (kind,))
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (b"x" * 10, "c.bin", "image/jpeg"))
        return approved_target(manager, dest, asset_id=asset["id"])

    def test_the_sequence_is_init_append_finalize(self, manager, api, monkeypatch):
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch)
        fake = api({"media_id_string": "99"}, {}, {}, post("1"))
        x.publish(target, dest)
        commands = []
        for call in fake.calls[:3]:
            raw = call["payload"]
            commands.append(raw.get("command") if raw else "multipart")
        assert commands[0] == "INIT"
        assert commands[2] == "FINALIZE"

    def test_a_large_file_is_sent_in_chunks(self, manager, api, monkeypatch):
        dest = destination(account())
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,'video','upload','v.mp4','video/mp4',10,'s','k','{}')
                       RETURNING id""")
        big = b"v" * int(x.CHUNK_BYTES * 2.5)
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (big, "v.mp4", "video/mp4"))
        target = approved_target(manager, dest, asset_id=asset["id"])
        fake = api({"media_id_string": "99"}, {}, {}, {}, {}, post("1"))
        x.publish(target, dest)
        # INIT + three APPENDs + FINALIZE + the post itself.
        assert len(fake.calls) == 6

    def test_a_video_is_polled_until_processing_succeeds(self, manager, api, monkeypatch):
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch, kind="video")
        monkeypatch.setattr(x.time, "sleep", lambda s: None)
        fake = api({"media_id_string": "99"},
                   {},
                   {"processing_info": {"state": "pending", "check_after_secs": 1}},
                   {"processing_info": {"state": "in_progress", "check_after_secs": 1}},
                   {"processing_info": {"state": "succeeded"}},
                   post("1"))
        assert x.publish(target, dest)["external_post_id"] == "1"
        assert any("command=STATUS" in c["url"] for c in fake.calls)

    def test_failed_processing_refuses_the_whole_post(self, manager, api, monkeypatch):
        """The reviewer approved a post with this image in it."""
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch, kind="video")
        monkeypatch.setattr(x.time, "sleep", lambda s: None)
        # The failure arrives on FINALIZE itself, which is the third call: INIT, APPEND,
        # FINALIZE. An image comes back from FINALIZE with no processing_info at all, which is
        # why the common case makes no STATUS call.
        api({"media_id_string": "99"}, {},
            {"processing_info": {"state": "failed",
                                 "error": {"message": "UnsupportedMedia"}}})
        result = x.publish(target, dest)
        assert "could not be uploaded" in result["error"]
        assert "UnsupportedMedia" in result["error"]
        assert "external_post_id" not in result

    def test_endless_processing_is_capped(self, manager, api, monkeypatch):
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch, kind="video")
        monkeypatch.setenv("X_MEDIA_POLL_ATTEMPTS", "2")
        monkeypatch.setattr(x.time, "sleep", lambda s: None)
        api({"media_id_string": "99"}, {},
            {"processing_info": {"state": "pending", "check_after_secs": 1}},
            *[{"processing_info": {"state": "pending", "check_after_secs": 1}}] * 5)
        result = x.publish(target, dest)
        assert "still processing" in result["error"]

    def test_no_media_id_from_init_refuses(self, manager, api, monkeypatch):
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch)
        api({}, post("1"))
        result = x.publish(target, dest)
        assert "no media id" in result["error"]

    def test_an_upload_failure_sends_no_post(self, manager, api, monkeypatch):
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch)
        api(connectors.ConnectorError("X refused the upload (HTTP 413)."))
        result = x.publish(target, dest)
        assert "413" in result["error"]
        assert "external_post_id" not in result

    def test_media_is_attached_to_the_head_only(self, manager, api, monkeypatch):
        """X shows media against the post carrying it; repeating it down a thread is wrong."""
        dest = destination(account())
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,'image','upload','c.jpg','image/jpeg',10,'s','k','{}')
                       RETURNING id""")
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (b"jpg", "c.jpg", "image/jpeg"))
        target = approved_target(manager, dest, "one.\n---\ntwo.", asset_id=asset["id"])
        fake = api({"media_id_string": "99"}, {}, {}, post("1"), post("2"))
        x.publish(target, dest)
        posts = [c for c in fake.calls if c["payload"].get("text")]
        assert posts[0]["payload"]["media"] == {"media_ids": ["99"]}
        assert "media" not in posts[1]["payload"]

    def test_a_resumed_thread_does_not_upload_again(self, manager, api, monkeypatch):
        """The media went up with the head post; a second upload would be paid for twice."""
        dest = destination(account())
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,'image','upload','c.jpg','image/jpeg',10,'s','k','{}')
                       RETURNING id""")
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (b"jpg", "c.jpg", "image/jpeg"))
        target = approved_target(manager, dest, "one.\n---\ntwo.", asset_id=asset["id"])
        api({"media_id_string": "99"}, {}, {}, post("1"),
            connectors.ConnectorError("boom"))
        x.publish(target, dest)

        second = api(post("2"))
        x.publish(target, dest)
        assert all("media/upload" not in c["url"] for c in second.calls)
        assert len(second.calls) == 1

    def test_the_media_category_follows_the_asset_kind(self, manager, api, monkeypatch):
        dest = destination(account())
        target = self._with_image(manager, dest, monkeypatch, kind="video")
        monkeypatch.setattr(x.time, "sleep", lambda s: None)
        fake = api({"media_id_string": "99"}, {}, {}, post("1"))
        x.publish(target, dest)
        assert fake.calls[0]["payload"]["media_category"] == "tweet_video"

    def test_a_malformed_poll_cap_falls_back(self, monkeypatch):
        monkeypatch.setenv("X_MEDIA_POLL_ATTEMPTS", "lots")
        assert x._max_processing_polls() == 20

    def test_an_empty_body_is_refused(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET body = '' WHERE id = %s", (target["id"],))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert "none" in x.publish(target, dest)["error"]


class TestThread:
    def test_each_part_is_sent_in_order(self, manager, api):
        dest = destination(account())
        fake = api(post("1"), post("2"), post("3"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        x.publish(target, dest)
        assert fake.texts == ["one.", "two.", "three."]

    def test_each_post_replies_to_the_previous_one(self, manager, api):
        dest = destination(account())
        fake = api(post("1"), post("2"), post("3"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        x.publish(target, dest)
        assert fake.replies_to == [None, "1", "2"]

    def test_the_head_post_is_what_the_target_records(self, manager, api):
        dest = destination(account())
        api(post("1"), post("2"), post("3"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        assert x.publish(target, dest)["external_post_id"] == "1"

    def test_every_post_id_is_recorded_in_order(self, manager, api):
        dest = destination(account())
        api(post("1"), post("2"), post("3"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        x.publish(target, dest)
        rows = social.posts_of(target["id"])
        assert [(r["sequence"], r["provider_post_id"]) for r in rows] == \
            [(0, "1"), (1, "2"), (2, "3")]

    def test_the_destination_clock_advances_once(self, manager, api):
        dest = destination(account())
        api(post("1"), post("2"))
        target = approved_target(manager, dest, "one.\n---\ntwo.")
        x.publish(target, dest)
        assert social.destination(dest["id"], 1)["last_posted_at"] is not None

    def test_a_community_is_set_on_the_head_only(self, manager, api, monkeypatch):
        """A reply inherits its parent's placement; sending the field on one is rejected."""
        monkeypatch.setenv("X_COMMUNITY_ID", "c-9")
        dest = destination(account())
        fake = api(post("1"), post("2"))
        target = approved_target(manager, dest, "one.\n---\ntwo.")
        x.publish(target, dest)
        assert fake.calls[0]["payload"]["community_id"] == "c-9"
        assert "community_id" not in fake.calls[1]["payload"]


class TestCost:
    def test_the_estimate_covers_every_post_before_the_first_is_sent(self, manager, api,
                                                                     monkeypatch):
        seen = []
        monkeypatch.setattr(creative, "budget_refusal",
                            lambda org, provider, _x, total: seen.append(total) or "")
        dest = destination(account())
        api(post("1"), post("2"), post("3"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        x.publish(target, dest)
        assert seen == [pytest.approx(0.03)]

    def test_a_budget_refusal_names_the_thread_size_and_sends_nothing(self, manager, api,
                                                                      monkeypatch):
        monkeypatch.setattr(creative, "budget_refusal", lambda *a, **k: "Budget exhausted.")
        dest = destination(account())
        fake = api(post("1"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        result = x.publish(target, dest)
        assert "Budget exhausted." in result["error"]
        assert "3 post(s)" in result["error"]
        assert fake.calls == []

    def test_an_unpriced_thread_is_refused_rather_than_sent(self, manager, api, monkeypatch):
        dest = destination(account())
        target = approved_target(manager, dest, "one.\n---\ntwo.")
        # Readiness is bypassed to reach the per-post estimate with no rate configured.
        monkeypatch.setattr(connectors, "readiness", lambda p: (True, "ok"))
        monkeypatch.delenv("X_USD_PER_POST", raising=False)
        fake = api(post("1"))
        assert "could not be determined" in x.publish(target, dest)["error"]
        assert fake.calls == []

    def test_spend_is_recorded_once_per_published_post(self, manager, api, money):
        dest = destination(account())
        api(post("1"), post("2"), post("3"))
        target = approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")
        x.publish(target, dest)
        assert len(money) == 3
        assert [m["metadata"]["thread_part"] for m in money] == [1, 2, 3]

    def test_each_spend_row_is_keyed_to_its_sequence(self, manager, api, money):
        """So a resumed thread cannot record the same post's cost twice."""
        dest = destination(account())
        api(post("1"), post("2"))
        target = approved_target(manager, dest, "one.\n---\ntwo.")
        x.publish(target, dest)
        refs = [m["request_reference"] for m in money]
        assert len(set(refs)) == 2
        assert all(f":seq:{i}" in refs[i] for i in range(2))


class TestPartialFailureAndResume:
    def _three(self, manager, dest):
        return approved_target(manager, dest, "one.\n---\ntwo.\n---\nthree.")

    def test_a_failure_part_way_is_not_reported_as_published(self, manager, api):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("X refused the request (HTTP 500)."))
        result = x.publish(self._three(manager, dest), dest)
        assert "external_post_id" not in result
        assert "stopped at post 2 of 3" in result["error"]

    def test_the_posts_that_landed_stay_recorded(self, manager, api):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("boom"))
        target = self._three(manager, dest)
        x.publish(target, dest)
        assert [r["provider_post_id"] for r in social.posts_of(target["id"])] == ["1"]

    def test_the_error_says_a_retry_will_not_repeat_them(self, manager, api):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("boom"))
        result = x.publish(self._three(manager, dest), dest)
        assert "will not repeat" in result["error"]

    def test_a_retry_sends_only_the_missing_posts(self, manager, api):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("boom"))
        target = self._three(manager, dest)
        x.publish(target, dest)

        second = api(post("2"), post("3"))
        result = x.publish(target, dest)
        assert second.texts == ["two.", "three."]
        assert result["external_post_id"] == "1"

    def test_the_retry_replies_to_the_post_that_already_existed(self, manager, api):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("boom"))
        target = self._three(manager, dest)
        x.publish(target, dest)

        second = api(post("2"), post("3"))
        x.publish(target, dest)
        assert second.replies_to == ["1", "2"]

    def test_a_retry_never_duplicates_a_recorded_post(self, manager, api):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("boom"))
        target = self._three(manager, dest)
        x.publish(target, dest)
        api(post("2"), post("3"))
        x.publish(target, dest)
        rows = social.posts_of(target["id"])
        assert [r["sequence"] for r in rows] == [0, 1, 2]
        assert len({r["provider_post_id"] for r in rows}) == 3

    def test_a_retry_only_pays_for_the_missing_posts(self, manager, api, money):
        dest = destination(account())
        api(post("1"), connectors.ConnectorError("boom"))
        target = self._three(manager, dest)
        x.publish(target, dest)
        money.clear()
        api(post("2"), post("3"))
        x.publish(target, dest)
        assert len(money) == 2

    def test_a_fully_published_thread_settles_without_sending_again(self, manager, api):
        """A lost response must not become three new posts."""
        dest = destination(account())
        api(post("1"), post("2"), post("3"))
        target = self._three(manager, dest)
        x.publish(target, dest)

        third = api(post("9"))
        result = x.publish(target, dest)
        assert third.calls == []
        assert result["external_post_id"] == "1"


class TestThroughTheGate:
    def test_an_unapproved_thread_is_refused_before_any_call(self, manager, api):
        dest = destination(account())
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["x"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("""UPDATE social_platform_targets SET destination_id = %s, account_id = %s
              WHERE id = %s""", (dest["id"], dest["social_account_id"], target["id"]))
        social.register()
        fake = api(post("1"))
        assert "refused" in publishing.publish_target(target["id"])
        assert fake.calls == []

    def test_an_approved_thread_publishes_through_the_normal_path(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, "one.\n---\ntwo.")
        social.register()
        api(post("1"), post("2"))
        result = publishing.publish_target(target["id"])
        assert result.get("published") == "x"
        row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert row["status"] == "published"
        assert row["external_post_id"] == "1"

    def test_a_partial_thread_leaves_the_target_failed(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, "one.\n---\ntwo.")
        social.register()
        api(post("1"), connectors.ConnectorError("boom"))
        publishing.publish_target(target["id"])
        row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert row["status"] == "failed"
        assert row["external_post_id"] is None
        assert "stopped at post 2" in row["last_error"]

    def test_the_provider_replaces_the_single_post_connector(self):
        """Deliberate: the thread path is a superset and refuses media rather than dropping it."""
        connectors.register()
        social.register()
        assert publishing.CONNECTORS["x"] is x.publish
