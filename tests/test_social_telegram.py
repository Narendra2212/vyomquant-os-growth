"""Telegram multi-destination publishing: tokens, permissions, escaping, rate limits.

No Telegram round trip has been exercised against the live platform. What is verified is
everything that can be without a bot token, and the four properties that would be damaging:

**A token is never read from the wrong place.** Destination, then account, then the deployment
fallback — and a decryption failure is reported rather than falling through to the next source,
because falling through would publish from the wrong bot.

**A channel's posting right is checked, not assumed.** `administrator` alone does not grant
`can_post_messages`, and that is the most common reason a channel publish fails.

**Approved text is never silently mangled.** Under MarkdownV2 an unescaped reserved character is
a refusal naming the character and its position, or the body is escaped wholesale — never
half-repaired.

**The old single-chat path is untouched.** A target naming no destination is handed straight back
to `connectors.publish_telegram`.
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
TEST_KEY_2 = "zAcsQz1i5wCKNAvtPZRgaA2TSS-fzG_4hL2Wd7mBKlo="

CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw")
BOT = "123456:AAHfake-token-for-tests-only"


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
    monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "true")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_API_BASE", raising=False)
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


def account(token=None, external_id="vyomquant-bot"):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, token_ciphertext)
                  VALUES (1,'telegram',%s,'VyomQuant Bot',%s) RETURNING *""",
               (external_id, crypto.encrypt(token) if token else None))


def destination(acct, chat="@vyomquant", secret=None, name="VyomQuant channel"):
    dest = social.create_destination(
        org_id=1, account_id=acct["id"], platform="telegram",
        external_destination_id=chat, destination_name=name, connection_mode="bot",
        destination_type="channel", secret=secret)
    q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
    social.confirm_posting(dest["id"], 1, auth.CURRENT_USER.get())
    return social.destination(dest["id"], 1)


def approved_target(manager, dest, body=CLEAN, asset_id=None, options=None):
    item = publishing.create_item(org_id=1, creator=manager, title="Post", body=body,
                                  platforms=["telegram"], asset_id=asset_id)
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'approved', body = %s,
                options = %s
          WHERE item_id = %s""",
      (dest["id"], dest["social_account_id"], body, json.dumps(options or {}), item["id"]))
    return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))


class Api:
    """Scripted Bot API replies, recording every call."""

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

    def form(self, index=-1):
        import urllib.parse
        raw = self.calls[index]["data"] or b""
        ctype = self.calls[index]["headers"].get("Content-Type", "")
        if "multipart" in ctype:
            return {"_multipart": raw}
        return dict(urllib.parse.parse_qsl(raw.decode()))


def ok(result):
    return {"ok": True, "result": result}


def refused(description, retry_after=None):
    body = {"ok": False, "description": description}
    if retry_after is not None:
        body["parameters"] = {"retry_after": retry_after}
    return body


@pytest.fixture
def api(monkeypatch):
    def install(*replies):
        fake = Api(*replies)
        monkeypatch.setattr(connectors, "_json_request", fake)
        return fake
    return install


# =============================================================================================
# escaping
# =============================================================================================

class TestEscaping:
    def test_every_reserved_character_is_escaped(self):
        escaped = tg.escape_markdown_v2(tg.MARKDOWN_V2_RESERVED)
        for char in tg.MARKDOWN_V2_RESERVED:
            assert f"\\{char}" in escaped

    def test_a_backslash_is_escaped_too(self):
        """Otherwise a literal backslash would escape the character after it."""
        assert tg.escape_markdown_v2("a\\b") == "a\\\\b"

    def test_ordinary_prose_becomes_safe(self):
        assert tg.unescaped_markdown_v2(tg.escape_markdown_v2("Up 50% - see docs.")) == []

    def test_escaping_leaves_plain_words_alone(self):
        assert tg.escape_markdown_v2("hello world") == "hello world"

    def test_html_escapes_the_three_markup_characters(self):
        assert tg.escape_html("a < b & c > d") == "a &lt; b &amp; c &gt; d"

    def test_html_leaves_quotes_alone(self):
        """Telegram's HTML subset does not need them, and escaping would show &quot;."""
        assert tg.escape_html('say "hi"') == 'say "hi"'

    def test_an_unescaped_character_is_located(self):
        assert tg.unescaped_markdown_v2("Plain text.") == [(10, ".")]

    def test_an_already_escaped_character_is_not_reported(self):
        assert tg.unescaped_markdown_v2("Plain text\\.") == []

    def test_clean_text_has_nothing_to_report(self):
        assert tg.unescaped_markdown_v2("no reserved characters here") == []


# =============================================================================================
# token resolution
# =============================================================================================

class TestTokenResolution:
    def test_the_destinations_own_token_wins(self, manager):
        acct = account(token="account-token")
        dest = destination(acct, secret="destination-token")
        assert tg.resolve_token(dest, acct) == "destination-token"

    def test_the_accounts_token_is_next(self, manager):
        acct = account(token="account-token")
        dest = destination(acct)
        assert tg.resolve_token(dest, acct) == "account-token"

    def test_the_deployment_wide_token_is_the_fallback(self, manager, monkeypatch):
        """So an existing deployment keeps working after this code lands."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "global-token")
        acct = account()
        assert tg.resolve_token(destination(acct), acct) == "global-token"

    def test_a_stored_token_beats_the_deployment_wide_one(self, manager, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "global-token")
        acct = account(token="account-token")
        assert tg.resolve_token(destination(acct), acct) == "account-token"

    def test_no_token_anywhere_names_what_to_do(self, manager):
        acct = account()
        with pytest.raises(connectors.ConnectorError, match="No Telegram bot token"):
            tg.resolve_token(destination(acct), acct)

    def test_an_unreadable_destination_token_is_reported_not_skipped(self, manager, monkeypatch):
        """Falling through to the next source would publish from the wrong bot."""
        acct = account(token="account-token")
        dest = destination(acct, secret="destination-token")
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        with pytest.raises(connectors.ConnectorError, match="own bot token"):
            tg.resolve_token(dest, acct)

    def test_an_unreadable_account_token_is_reported_not_skipped(self, manager, monkeypatch):
        acct = account(token="account-token")
        dest = destination(acct)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "global-token")
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        with pytest.raises(connectors.ConnectorError, match="organisation's Telegram bot token"):
            tg.resolve_token(dest, acct)

    def test_a_token_is_encrypted_in_the_column(self, manager):
        acct = account(token="account-token")
        raw = one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                  (acct["id"],))["token_ciphertext"]
        assert "account-token" not in raw
        assert raw.startswith("v1:")


# =============================================================================================
# readiness
# =============================================================================================

class TestReadiness:
    def test_being_switched_off_is_reported(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "false")
        assert tg.readiness().ok is False
        assert "TELEGRAM_PUBLISH_ENABLED" in tg.readiness().detail
        assert tg.mode() == "disabled"

    def test_per_organisation_tokens_are_ready_without_a_global_one(self):
        """The old connector required TELEGRAM_BOT_TOKEN; per-org storage does not."""
        assert tg.readiness().ok is True
        assert tg.mode() == "bot-per-org"

    def test_a_global_token_is_reported_as_such(self, monkeypatch):
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "global")
        assert tg.readiness().ok is True
        assert tg.mode() == "bot-global"

    def test_no_global_token_and_no_key_is_not_ready(self, monkeypatch):
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        assert tg.readiness().ok is False
        assert "SOCIAL_SECRET_KEY" in tg.readiness().detail


# =============================================================================================
# verification
# =============================================================================================

class TestVerify:
    def test_a_channel_admin_with_posting_rights_is_active(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"id": 9, "username": "vqbot"}),
            ok({"type": "channel", "title": "VyomQuant"}),
            ok({"status": "administrator", "can_post_messages": True}))
        verdict = tg.verify(dest)
        assert verdict.status == "active"
        assert "vqbot" in verdict.detail
        assert "can_post_messages" in verdict.permissions

    def test_the_three_calls_are_getme_getchat_getchatmember(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"id": 9, "username": "vqbot"}),
                   ok({"type": "channel", "title": "V"}),
                   ok({"status": "administrator", "can_post_messages": True}))
        tg.verify(dest)
        assert fake.methods == ["getMe", "getChat", "getChatMember"]

    def test_an_admin_without_posting_rights_is_refused_specifically(self, manager, api):
        """The single most common reason a channel publish fails."""
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"id": 9, "username": "vqbot"}),
            ok({"type": "channel", "title": "V"}),
            ok({"status": "administrator", "can_post_messages": False}))
        verdict = tg.verify(dest)
        assert verdict.status == "needs_permission"
        assert "Post Messages" in verdict.detail
        assert "separate right" in verdict.detail

    def test_a_non_admin_in_a_channel_is_refused(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"id": 9, "username": "vqbot"}),
            ok({"type": "channel", "title": "V"}),
            ok({"status": "member"}))
        assert tg.verify(dest).status == "needs_permission"

    def test_a_plain_member_of_a_group_can_post(self, manager, api):
        """A group is not a channel: membership is enough unless the group restricts it."""
        acct = account(token=BOT)
        dest = destination(acct, chat="-1001234567890", name="Founders")
        api(ok({"id": 9, "username": "vqbot"}),
            ok({"type": "supergroup", "title": "Founders"}),
            ok({"status": "member"}))
        assert tg.verify(dest).status == "active"

    def test_a_bot_that_was_removed_is_reported(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"id": 9, "username": "vqbot"}),
            ok({"type": "channel", "title": "V"}),
            ok({"status": "kicked"}))
        verdict = tg.verify(dest)
        assert verdict.status == "needs_permission"
        assert "not in" in verdict.detail

    def test_a_bad_token_fails_at_getme(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(refused("Unauthorized"))
        verdict = tg.verify(dest)
        assert verdict.status in ("unverified", "revoked")
        assert "getMe" in verdict.detail

    def test_an_unresolvable_chat_is_distinguished_from_a_bad_token(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"id": 9, "username": "vqbot"}), refused("chat not found"))
        verdict = tg.verify(dest)
        assert verdict.status == "needs_permission"
        assert "vqbot" in verdict.detail
        assert "administrator" in verdict.detail

    def test_no_token_is_reported_before_any_call(self, manager, api):
        acct = account()
        dest = destination(acct)
        fake = api(ok({"id": 9}))
        assert tg.verify(dest).status == "needs_permission"
        assert fake.calls == []

    def test_being_switched_off_skips_verification(self, manager, monkeypatch):
        acct = account(token=BOT)
        dest = destination(acct)
        monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "false")
        assert tg.verify(dest).status == "unverified"


# =============================================================================================
# publishing
# =============================================================================================

class TestPublishText:
    def test_a_plain_message_is_sent(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 42}))
        result = tg.publish(approved_target(manager, dest), dest)
        assert result["external_post_id"] == "42"
        assert fake.methods == ["sendMessage"]
        assert fake.form()["text"] == CLEAN

    def test_the_chat_id_comes_from_the_destination(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct, chat="@vyomquant_tech")
        fake = api(ok({"message_id": 42}))
        tg.publish(approved_target(manager, dest), dest)
        assert fake.form()["chat_id"] == "@vyomquant_tech"

    def test_a_public_channel_gets_a_message_url(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct, chat="@vyomquant")
        api(ok({"message_id": 42}))
        result = tg.publish(approved_target(manager, dest), dest)
        assert result["external_url"] == "https://t.me/vyomquant/42"

    def test_a_private_group_gets_no_url_rather_than_a_dead_one(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct, chat="-1001234567890")
        api(ok({"message_id": 42}))
        assert tg.publish(approved_target(manager, dest), dest)["external_url"] == ""

    def test_the_post_is_recorded(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"message_id": 42}))
        target = approved_target(manager, dest)
        tg.publish(target, dest)
        assert [r["provider_post_id"] for r in social.posts_of(target["id"])] == ["42"]

    def test_the_destination_clock_advances(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({"message_id": 42}))
        tg.publish(approved_target(manager, dest), dest)
        assert social.destination(dest["id"], 1)["last_posted_at"] is not None

    def test_no_message_id_is_a_failure_rather_than_a_publication(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(ok({}))
        result = tg.publish(approved_target(manager, dest), dest)
        assert "external_post_id" not in result
        assert "cannot be confirmed" in result["error"]

    def test_being_switched_off_refuses_before_any_call(self, manager, api, monkeypatch):
        acct = account(token=BOT)
        dest = destination(acct)
        monkeypatch.setenv("TELEGRAM_PUBLISH_ENABLED", "false")
        fake = api(ok({"message_id": 1}))
        assert "TELEGRAM_PUBLISH_ENABLED" in tg.publish(approved_target(manager, dest),
                                                        dest)["error"]
        assert fake.calls == []

    def test_an_empty_message_is_refused(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET body = '' WHERE id = %s", (target["id"],))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert "nothing to send" in tg.publish(target, dest)["error"]

    def test_a_silent_post_sets_the_flag(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        tg.publish(approved_target(manager, dest, options={"telegram_silent": True}), dest)
        assert fake.form()["disable_notification"] == "true"

    def test_a_preview_can_be_disabled(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        tg.publish(approved_target(manager, dest,
                                   options={"telegram_disable_preview": True}), dest)
        assert json.loads(fake.form()["link_preview_options"]) == {"is_disabled": True}


class TestPublishFormatting:
    def test_no_parse_mode_is_the_default(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        tg.publish(approved_target(manager, dest), dest)
        assert "parse_mode" not in fake.form()

    def test_an_unknown_parse_mode_is_refused(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        result = tg.publish(
            approved_target(manager, dest, options={"telegram_parse_mode": "Markdown"}), dest)
        assert "not a Telegram parse mode" in result["error"]
        assert fake.calls == []

    def test_unescaped_markdown_is_refused_with_the_character_and_position(self, manager, api):
        """Telegram would reject the whole message; this says which character and where."""
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        result = tg.publish(
            approved_target(manager, dest, body="Up 50% today.",
                            options={"telegram_parse_mode": "MarkdownV2"}), dest)
        assert "unescaped '.'" in result["error"]
        assert "position" in result["error"]
        assert fake.calls == []

    def test_the_escape_option_makes_prose_safe(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        tg.publish(approved_target(manager, dest, body="Up 50% today.",
                                   options={"telegram_parse_mode": "MarkdownV2",
                                            "telegram_escape": True}), dest)
        assert fake.form()["text"] == "Up 50% today\\."
        assert fake.form()["parse_mode"] == "MarkdownV2"

    def test_html_mode_escapes_markup_characters(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        tg.publish(approved_target(manager, dest, body="risk < reward",
                                   options={"telegram_parse_mode": "HTML",
                                            "telegram_escape": True}), dest)
        assert fake.form()["text"] == "risk &lt; reward"

    def test_already_escaped_markdown_passes_through(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        fake = api(ok({"message_id": 1}))
        result = tg.publish(
            approved_target(manager, dest, body="Up 50% today\\.",
                            options={"telegram_parse_mode": "MarkdownV2"}), dest)
        assert result["external_post_id"] == "1"
        assert fake.form()["text"] == "Up 50% today\\."


class TestPublishMedia:
    def _asset(self, kind="image", filename="card.jpg", mime="image/jpeg"):
        return one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                sha256, storage_key, probe)
                      VALUES (1,%s,'upload',%s,%s,1024,'s','k','{}') RETURNING id""",
                   (kind, filename, mime))

    @pytest.mark.parametrize("kind,method", [("image", "sendPhoto"), ("video", "sendVideo"),
                                             ("document", "sendDocument")])
    def test_the_right_method_is_used_per_kind(self, manager, api, monkeypatch, kind, method):
        acct = account(token=BOT)
        dest = destination(acct)
        asset = self._asset(kind=kind)
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (b"bytes", "f.bin", "application/octet-stream"))
        fake = api(ok({"message_id": 7}))
        tg.publish(approved_target(manager, dest, asset_id=asset["id"]), dest)
        assert fake.methods == [method]

    def test_the_text_becomes_the_caption(self, manager, api, monkeypatch):
        acct = account(token=BOT)
        dest = destination(acct)
        asset = self._asset()
        monkeypatch.setattr(connectors, "_fetch_bytes",
                            lambda a, **kw: (b"bytes", "card.jpg", "image/jpeg"))
        fake = api(ok({"message_id": 7}))
        tg.publish(approved_target(manager, dest, asset_id=asset["id"]), dest)
        body = fake.form()["_multipart"]
        assert b'name="caption"' in body
        assert CLEAN.encode() in body

    def test_an_over_length_body_is_refused_by_the_platform_spec(self, manager, api):
        """The binding limit is `media.PLATFORM_SPECS["telegram"].text_limit`, which is 1024.

        That is the caption ceiling, used there as one conservative number for the platform, and
        it is also what `publishing.validate_target` enforces at approval. So a longer body never
        reaches the caption-versus-message distinction below.
        """
        acct = account(token=BOT)
        dest = destination(acct)
        asset = self._asset()
        target = approved_target(manager, dest, asset_id=asset["id"])
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s",
          ("x" * 1100, target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        fake = api(ok({"message_id": 1}))
        result = tg.publish(target, dest)
        assert "1024" in result["error"]
        assert fake.calls == []

    def test_the_caption_guard_fires_if_the_spec_is_ever_raised(self, manager, api,
                                                                monkeypatch):
        """Kept for the day someone raises the spec to 4096 to allow longer text posts.

        A 2,000-character body is then legal as a text message and illegal as a caption, and
        this is the guard that explains that instead of letting Telegram reject it.
        """
        import dataclasses

        from growth_api.app import media
        raised = dataclasses.replace(media.PLATFORM_SPECS["telegram"], text_limit=4096)
        monkeypatch.setitem(media.PLATFORM_SPECS, "telegram", raised)

        acct = account(token=BOT)
        dest = destination(acct)
        asset = self._asset()
        target = approved_target(manager, dest, asset_id=asset["id"])
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s",
          ("x" * 2000, target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        fake = api(ok({"message_id": 1}))
        result = tg.publish(target, dest)
        assert "1024" in result["error"]
        assert "media caption" in result["error"]
        assert fake.calls == []

    def test_the_same_long_text_is_fine_without_media_once_the_spec_allows_it(self, manager,
                                                                              api, monkeypatch):
        import dataclasses

        from growth_api.app import media
        raised = dataclasses.replace(media.PLATFORM_SPECS["telegram"], text_limit=4096)
        monkeypatch.setitem(media.PLATFORM_SPECS, "telegram", raised)

        acct = account(token=BOT)
        dest = destination(acct)
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s",
          ("x" * 2000, target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        api(ok({"message_id": 1}))
        assert tg.publish(target, dest)["external_post_id"] == "1"


class TestRateLimits:
    def test_the_retry_after_comes_from_telegrams_parameters(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(refused("Too Many Requests", retry_after=17))
        with pytest.raises(tg.RateLimited) as exc:
            tg.publish(approved_target(manager, dest), dest)
        assert exc.value.retry_after == 17

    def test_an_absurd_wait_is_capped(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(refused("Too Many Requests", retry_after=99999))
        with pytest.raises(tg.RateLimited) as exc:
            tg.publish(approved_target(manager, dest), dest)
        assert exc.value.retry_after == 900.0

    def test_a_rate_limit_is_still_a_connector_error(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(refused("Too Many Requests", retry_after=5))
        with pytest.raises(connectors.ConnectorError):
            tg.publish(approved_target(manager, dest), dest)


class TestErrorExplanation:
    @pytest.mark.parametrize("description", ["not enough rights to send text messages",
                                             "Bad Request: chat not found",
                                             "bot is not a member of the channel chat"])
    def test_the_setup_step_is_appended(self, manager, api, description):
        """Telegram's own wording is accurate and useless to someone who does not already know."""
        acct = account(token=BOT)
        dest = destination(acct)
        api(refused(description))
        with pytest.raises(connectors.ConnectorError, match="administrator"):
            tg.publish(approved_target(manager, dest), dest)

    def test_an_unrelated_refusal_is_passed_through_unchanged(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        api(refused("Bad Request: message is too long"))
        with pytest.raises(connectors.ConnectorError, match="too long"):
            tg.publish(approved_target(manager, dest), dest)


class TestBackwardCompatibility:
    def test_a_target_with_no_destination_uses_the_old_single_chat_path(self, manager,
                                                                        monkeypatch):
        """Untouched behaviour for every target created before destinations existed."""
        called = []
        monkeypatch.setattr(connectors, "publish_telegram",
                            lambda t: called.append(t["id"]) or {"external_post_id": "old"})
        acct = account(token=BOT)
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["telegram"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("UPDATE social_platform_targets SET account_id = %s WHERE id = %s",
          (acct["id"], target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert tg.publish(target, None)["external_post_id"] == "old"
        assert called == [target["id"]]


class TestThroughTheGate:
    def test_an_unapproved_target_is_refused_before_any_call(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["telegram"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("""UPDATE social_platform_targets SET destination_id = %s, account_id = %s
              WHERE id = %s""", (dest["id"], acct["id"], target["id"]))
        social.register()
        fake = api(ok({"message_id": 1}))
        assert "refused" in publishing.publish_target(target["id"])
        assert fake.calls == []

    def test_an_approved_target_publishes_through_the_normal_path(self, manager, api):
        acct = account(token=BOT)
        dest = destination(acct)
        target = approved_target(manager, dest)
        social.register()
        api(ok({"message_id": 42}))
        assert publishing.publish_target(target["id"]).get("published") == "telegram"
        row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert row["status"] == "published"
        assert row["external_post_id"] == "42"

    def test_two_channels_from_one_bot_are_one_item(self, manager, api):
        """The requirement the destination model exists for."""
        acct = account(token=BOT)
        first = destination(acct, chat="@vyomquant", name="Brand")
        second = destination(acct, chat="@vyomquant_tech", name="Tech")
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["telegram"])
        a = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("""UPDATE social_platform_targets
                SET destination_id = %s, account_id = %s, status = 'approved' WHERE id = %s""",
          (first["id"], acct["id"], a["id"]))
        b = one("""INSERT INTO social_platform_targets
                     (org_id, item_id, platform, destination_id, account_id, status, body)
                   VALUES (1,%s,'telegram',%s,%s,'approved',%s) RETURNING *""",
                (item["id"], second["id"], acct["id"], "Tech-specific copy"))
        social.register()
        fake = api(ok({"message_id": 1}), ok({"message_id": 2}))
        publishing.publish_target(a["id"])
        publishing.publish_target(b["id"])
        chats = [dict(__import__("urllib.parse", fromlist=["parse_qsl"]).parse_qsl(
            c["data"].decode()))["chat_id"] for c in fake.calls]
        assert chats == ["@vyomquant", "@vyomquant_tech"]

    def test_the_provider_replaces_the_single_chat_connector(self):
        connectors.register()
        social.register()
        assert publishing.CONNECTORS["telegram"] is tg.publish
