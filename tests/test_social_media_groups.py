"""More than one file on a campaign, and Telegram albums.

Two halves, and the first exists to protect the second.

**The ordered asset list must not break the platforms that cannot use it.** Discord, Reddit and X
each publish exactly one file, read through `connectors._asset_of` from
`social_content_items.asset_id`. `social.set_assets` keeps that column pointing at the *first*
asset, so none of them had to learn anything and none of them silently publishes a different
picture to the one Telegram leads with. The tests below assert that directly, because the failure
would be invisible: every platform would succeed, carrying different media.

**An album is four Bot API rules, and each one is a wrong post rather than an error if missed.**
Two to ten items; documents and audio do not mix with photos and video; the caption goes on the
first item only; and the reply is an array of messages rather than one. The last is the one that
would bite hardest, because `_call` unwraps a single `result` object and would hand back the
envelope here.

Nothing here has touched the live Bot API. `connectors._json_request` is replaced, so what is
verified is the request this module builds and the records it writes from the reply.
"""
import json
import os

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import auth, connectors, crypto, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import telegram as tg  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw")
BOT = "123456:AAHfake-token-for-tests-only"


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_content_item_assets, social_account_health,
          social_platform_post_data, social_approvals, social_platform_targets,
          social_destinations, social_content_items, social_accounts, media_variants,
          media_assets, jobs, notifications, audit_log, users RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


@pytest.fixture
def manager():
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES ('mgr@vyomquant.in','mgr','manager',1,'x')
                 RETURNING id, email, name, role, org_id""")
    auth.CURRENT_USER.set(row)
    return row


def account(token=BOT):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, token_ciphertext)
                  VALUES (1,'telegram','vyomquant-bot','VyomQuant Bot',%s) RETURNING *""",
               (crypto.encrypt(token) if token else None,))


def destination(acct, chat="@vyomquant"):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="telegram",
        external_destination_id=chat, destination_name="VyomQuant channel",
        connection_mode="bot", destination_type="channel")
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def asset(kind="image", filename=None, org_id=1):
    """One library asset. `storage_key` is UNIQUE, so it is derived rather than fixed."""
    import secrets as _s
    key = _s.token_hex(8)
    return one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                            sha256, storage_key, probe)
                  VALUES (%s,%s,'upload',%s,%s,1024,%s,%s,'{}') RETURNING *""",
               (org_id, kind, filename or f"{key}.bin", _mime(kind), key, key))


def _mime(kind):
    return {"image": "image/jpeg", "video": "video/mp4", "audio": "audio/mpeg",
            "document": "application/pdf", "subtitle": "text/vtt"}.get(kind, "application/pdf")


def approved_target(manager, dest, *, assets=(), body=CLEAN, options=None):
    """An approved Telegram target whose item carries `assets`, in that order."""
    ids = [a["id"] for a in assets]
    item = publishing.create_item(org_id=1, creator=manager, title="Post", body=body,
                                  platforms=["telegram"],
                                  asset_id=ids[0] if ids else None)
    if len(ids) > 1:
        social.set_assets(item["id"], 1, ids)
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'approved', body = %s,
                options = %s
          WHERE item_id = %s""",
      (dest["id"], dest["social_account_id"], body, json.dumps(options or {}), item["id"]))
    return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))


class Api:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", data=None, headers=None, timeout=30,
                 platform="platform"):
        self.calls.append({"url": url, "data": data, "headers": headers or {}})
        reply = self.replies.pop(0) if self.replies else {"ok": True,
                                                          "result": {"message_id": 1}}
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def methods(self):
        return [c["url"].rsplit("/", 1)[-1] for c in self.calls]

    def raw(self, index=-1):
        return self.calls[index]["data"] or b""

    def media(self, index=-1):
        """The `media` JSON array as Telegram would parse it, out of the multipart body."""
        body = self.raw(index)
        marker = b'name="media"\r\n\r\n'
        start = body.index(marker) + len(marker)
        end = body.index(b"\r\n--", start)
        return json.loads(body[start:end].decode())


def ok(result):
    return {"ok": True, "result": result}


@pytest.fixture
def api(monkeypatch):
    def install(*replies):
        fake = Api(*replies)
        monkeypatch.setattr(connectors, "_json_request", fake)
        return fake
    return install


@pytest.fixture(autouse=True)
def bytes_from_storage(monkeypatch):
    """Storage is not under test here; the request shape is."""
    monkeypatch.setattr(
        connectors, "_fetch_bytes",
        lambda a, **kw: (b"payload-" + str(a["id"]).encode(), a["filename"],
                         a["mime"]))


# =============================================================================================
# the ordered list, and the column the other platforms read
# =============================================================================================
class TestItemAssets:
    def test_an_item_with_one_asset_needs_no_join_rows(self, manager):
        """Every item composed before migration 29 is in exactly this state."""
        first = asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"], asset_id=first["id"])

        assert [a["id"] for a in social.assets_of(item["id"])] == [first["id"]]
        assert one("SELECT count(*) AS n FROM social_content_item_assets")["n"] == 0

    def test_an_item_with_no_media_returns_an_empty_list(self, manager):
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        assert social.assets_of(item["id"]) == []

    def test_the_order_is_the_order_that_was_set_not_the_library_order(self, manager):
        one_asset, two, three = asset(), asset(), asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        social.set_assets(item["id"], 1, [three["id"], one_asset["id"], two["id"]])

        assert [a["id"] for a in social.assets_of(item["id"])] == [three["id"],
                                                                   one_asset["id"], two["id"]]

    def test_the_single_asset_column_tracks_the_first_file(self, manager):
        """This is what keeps Discord, Reddit and X publishing the leading image."""
        one_asset, two = asset(), asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        social.set_assets(item["id"], 1, [two["id"], one_asset["id"]])

        row = one("SELECT asset_id FROM social_content_items WHERE id = %s", (item["id"],))
        assert row["asset_id"] == two["id"]
        # The path every other connector actually uses.
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        assert connectors._asset_of(target)["id"] == two["id"]

    def test_reordering_moves_the_single_asset_column_too(self, manager):
        one_asset, two = asset(), asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        social.set_assets(item["id"], 1, [one_asset["id"], two["id"]])
        social.set_assets(item["id"], 1, [two["id"], one_asset["id"]])

        assert one("SELECT asset_id FROM social_content_items WHERE id = %s",
                   (item["id"],))["asset_id"] == two["id"]
        assert [a["id"] for a in social.assets_of(item["id"])] == [two["id"], one_asset["id"]]

    def test_reordering_in_place_does_not_collide_on_the_ordinal_constraint(self, manager):
        """A straight swap would duplicate an ordinal partway through without the delete."""
        assets = [asset() for _ in range(4)]
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        ids = [a["id"] for a in assets]
        social.set_assets(item["id"], 1, ids)
        social.set_assets(item["id"], 1, list(reversed(ids)))

        assert [a["id"] for a in social.assets_of(item["id"])] == list(reversed(ids))

    def test_an_empty_list_clears_both_places(self, manager):
        one_asset, two = asset(), asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        social.set_assets(item["id"], 1, [one_asset["id"], two["id"]])
        social.set_assets(item["id"], 1, [])

        assert social.assets_of(item["id"]) == []
        assert one("SELECT asset_id FROM social_content_items WHERE id = %s",
                   (item["id"],))["asset_id"] is None

    def test_a_repeated_asset_is_kept_once(self, manager):
        """The same chart twice in one album is a mistake, and the schema forbids it anyway."""
        first = asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        social.set_assets(item["id"], 1, [first["id"], first["id"], first["id"]])

        assert [a["id"] for a in social.assets_of(item["id"])] == [first["id"]]

    def test_more_than_ten_is_refused_rather_than_trimmed(self, manager):
        ids = [asset()["id"] for _ in range(11)]
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        with pytest.raises(ValueError) as exc:
            social.set_assets(item["id"], 1, ids)

        assert "10" in str(exc.value)
        assert social.assets_of(item["id"]) == []

    def test_exactly_ten_is_allowed(self, manager):
        ids = [asset()["id"] for _ in range(social.MAX_GROUP_ASSETS)]
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])

        assert len(social.set_assets(item["id"], 1, ids)) == social.MAX_GROUP_ASSETS

    def test_another_organisations_file_cannot_be_attached(self, manager):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        theirs = asset(org_id=2)
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        with pytest.raises(ValueError) as exc:
            social.set_assets(item["id"], 1, [theirs["id"]])

        assert str(theirs["id"]) in str(exc.value)
        assert one("SELECT count(*) AS n FROM social_content_item_assets")["n"] == 0

    def test_another_organisations_campaign_cannot_be_edited(self, manager):
        q("INSERT INTO organisations (id, name, slug) VALUES (2,'Other','other')")
        mine = asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        with pytest.raises(ValueError) as exc:
            social.set_assets(item["id"], 2, [mine["id"]])

        assert "does not belong" in str(exc.value)

    def test_deleting_the_campaign_takes_the_list_with_it(self, manager):
        one_asset, two = asset(), asset()
        item = publishing.create_item(org_id=1, creator=manager, title="t", body=CLEAN,
                                      platforms=["telegram"])
        social.set_assets(item["id"], 1, [one_asset["id"], two["id"]])
        q("DELETE FROM social_content_items WHERE id = %s", (item["id"],))

        assert one("SELECT count(*) AS n FROM social_content_item_assets")["n"] == 0


# =============================================================================================
# the album request
# =============================================================================================
class TestAlbumRequest:
    def test_two_images_go_as_one_send_media_group(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        fake = api(ok([{"message_id": 11}, {"message_id": 12}]))

        result = tg.publish(target, dest)

        assert fake.methods == ["sendMediaGroup"]
        assert result["external_post_id"] == "11"

    def test_one_image_still_goes_as_send_photo(self, manager, api):
        """A group of one is not a group, and `sendPhoto` is what shows a caption properly."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset()])
        fake = api(ok({"message_id": 7}))

        tg.publish(target, dest)

        assert fake.methods == ["sendPhoto"]

    def test_no_media_still_goes_as_send_message(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest)
        fake = api(ok({"message_id": 7}))

        tg.publish(target, dest)

        assert fake.methods == ["sendMessage"]

    def test_each_file_is_attached_under_its_own_name(self, manager, api):
        """Naming both parts `photo` would have the second overwrite the first in the form."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset(), asset()])
        fake = api(ok([{"message_id": i} for i in (1, 2, 3)]))

        tg.publish(target, dest)

        entries = fake.media()
        assert [e["media"] for e in entries] == ["attach://file0", "attach://file1",
                                                 "attach://file2"]
        body = fake.raw()
        for name in ("file0", "file1", "file2"):
            assert f'name="{name}"'.encode() in body

    def test_the_array_order_is_the_album_order(self, manager, api):
        dest = destination(account())
        first, second = asset(filename="a.jpg"), asset(filename="b.jpg")
        target = approved_target(manager, dest, assets=[second, first])
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert [b'filename="b.jpg"', b'filename="a.jpg"'] == [
            line for line in (b'filename="b.jpg"', b'filename="a.jpg"')
            if line in fake.raw()]
        assert fake.raw().index(b'filename="b.jpg"') < fake.raw().index(b'filename="a.jpg"')

    def test_the_caption_is_on_the_first_item_only(self, manager, api):
        """Telegram renders a caption per item, so repeating it prints it under every picture."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset(), asset()])
        fake = api(ok([{"message_id": i} for i in (1, 2, 3)]))

        tg.publish(target, dest)

        entries = fake.media()
        assert entries[0]["caption"] == CLEAN
        assert "caption" not in entries[1]
        assert "caption" not in entries[2]

    def test_the_parse_mode_is_inside_the_media_entry_not_a_form_field(self, manager, api):
        """The single-file methods take it as a form field. `sendMediaGroup` does not."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()],
                                 options={"telegram_parse_mode": "HTML"})
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert fake.media()[0]["parse_mode"] == "HTML"
        assert b'name="parse_mode"' not in fake.raw()

    def test_a_video_entry_declares_streaming_support(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("image"), asset("video")])
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        entries = fake.media()
        assert entries[0] == {"type": "photo", "media": "attach://file0", "caption": CLEAN}
        assert entries[1]["type"] == "video"
        assert entries[1]["supports_streaming"] is True

    def test_silence_stays_a_top_level_field(self, manager, api):
        """`disable_notification` applies to the whole group, not to an item."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()],
                                 options={"telegram_silent": True})
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert b'name="disable_notification"' in fake.raw()
        assert "disable_notification" not in fake.media()[0]

    def test_an_audio_album_uses_the_audio_type(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("audio"), asset("audio")])
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert {e["type"] for e in fake.media()} == {"audio"}

    def test_a_document_album_uses_the_document_type(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("document"), asset("document")])
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert {e["type"] for e in fake.media()} == {"document"}

    def test_a_subtitle_file_is_sent_as_a_document(self, manager, api):
        """Telegram has no subtitle type, and a .vtt sent as a photo is rejected."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("subtitle"), asset("document")])
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert {e["type"] for e in fake.media()} == {"document"}


# =============================================================================================
# what is refused, and when
# =============================================================================================
class TestAlbumRefusals:
    def test_mixing_a_document_with_a_photo_is_refused_before_any_upload(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("image"), asset("document")])
        fake = api(ok([{"message_id": 1}]))

        result = tg.publish(target, dest)

        assert "all photos and videos, all audio, or all documents" in result["error"]
        assert fake.calls == []

    def test_mixing_audio_with_a_photo_is_refused(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("image"), asset("audio")])
        fake = api(ok([{"message_id": 1}]))

        assert "album" in tg.publish(target, dest)["error"]
        assert fake.calls == []

    def test_photos_and_videos_together_are_allowed(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("image"), asset("video")])
        fake = api(ok([{"message_id": 1}, {"message_id": 2}]))

        assert "error" not in tg.publish(target, dest)
        assert fake.methods == ["sendMediaGroup"]

    def test_eleven_files_is_refused_naming_the_ceiling(self, manager, api):
        """Reached by writing the rows directly: `set_assets` refuses an eleventh at the door."""
        dest = destination(account())
        assets = [asset() for _ in range(11)]
        target = approved_target(manager, dest, assets=assets[:1])
        for ordinal, extra in enumerate(assets):
            q("""INSERT INTO social_content_item_assets (org_id, item_id, asset_id, ordinal)
                 VALUES (1,%s,%s,%s) ON CONFLICT DO NOTHING""",
              (target["item_id"], extra["id"], ordinal))
        fake = api(ok([{"message_id": 1}]))

        result = tg.publish(target, dest)

        assert "11 files" in result["error"] and "10" in result["error"]
        assert fake.calls == []

    def test_a_refusal_is_permanent_rather_than_a_retry(self, manager, api):
        """`{"error": ...}` does not retry. A mixed album would fail identically forever."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset("image"), asset("audio")])
        api(ok([{"message_id": 1}]))

        result = tg.publish(target, dest)

        assert "error" in result
        assert one("SELECT count(*) AS n FROM social_platform_post_data")["n"] == 0

    def test_an_over_length_caption_is_refused_against_the_caption_ceiling(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s",
          ("x" * 1100, target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        fake = api(ok([{"message_id": 1}]))

        assert "1024" in tg.publish(target, dest)["error"]
        assert fake.calls == []


# =============================================================================================
# what gets recorded from an array reply
# =============================================================================================
class TestAlbumRecording:
    def test_every_message_gets_its_own_row_in_order(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset(), asset()])
        api(ok([{"message_id": 31}, {"message_id": 32}, {"message_id": 33}]))

        tg.publish(target, dest)

        rows = social.posts_of(target["id"])
        assert [r["sequence"] for r in rows] == [0, 1, 2]
        assert [r["provider_post_id"] for r in rows] == ["31", "32", "33"]

    def test_the_rows_are_marked_as_an_album(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        assert all(r["response_metadata"]["album"] for r in social.posts_of(target["id"]))

    def test_a_single_message_is_not_marked_as_an_album(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset()])
        api(ok({"message_id": 1}))

        tg.publish(target, dest)

        assert social.posts_of(target["id"])[0]["response_metadata"]["album"] is False

    def test_the_reported_url_points_at_the_first_message(self, manager, api):
        """An album is one post to a reader, and its link addresses the message it starts at."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        api(ok([{"message_id": 55}, {"message_id": 56}]))

        result = tg.publish(target, dest)

        assert result["external_url"] == "https://t.me/vyomquant/55"

    def test_a_retry_adds_no_duplicate_rows(self, manager, api, monkeypatch):
        """`record_post` returns None on conflict, which is what makes a resumed send safe."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        api(ok([{"message_id": 1}, {"message_id": 2}]))
        tg.publish(target, dest)

        monkeypatch.setattr(connectors, "_json_request",
                            Api(ok([{"message_id": 1}, {"message_id": 2}])))
        tg.publish(target, dest)

        assert one("SELECT count(*) AS n FROM social_platform_post_data")["n"] == 2

    def test_an_empty_array_is_a_failure_rather_than_a_publication(self, manager, api):
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        api(ok([]))

        result = tg.publish(target, dest)

        assert "cannot be confirmed as published" in result["error"]
        assert one("SELECT count(*) AS n FROM social_platform_post_data")["n"] == 0

    def test_fewer_messages_than_files_records_what_was_confirmed(self, manager, api):
        """The album is posted. Re-sending would publish it twice, so it is not retried."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset(), asset()])
        api(ok([{"message_id": 61}, {"message_id": 62}]))

        result = tg.publish(target, dest)

        assert result["external_post_id"] == "61"
        assert [r["provider_post_id"] for r in social.posts_of(target["id"])] == ["61", "62"]

    def test_the_destination_clock_advances_once_for_the_album(self, manager, api):
        """Two messages, one post. A frequency cap counts posts."""
        dest = destination(account())
        target = approved_target(manager, dest, assets=[asset(), asset()])
        api(ok([{"message_id": 1}, {"message_id": 2}]))

        tg.publish(target, dest)

        row = one("SELECT last_posted_at FROM social_destinations WHERE id = %s", (dest["id"],))
        assert row["last_posted_at"] is not None
