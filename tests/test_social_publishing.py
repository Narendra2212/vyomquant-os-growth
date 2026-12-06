"""Multi-destination social publishing: the destination model, credential encryption, Discord.

WHAT THESE TESTS ARE FOR, AND WHAT THEY DELIBERATELY DO NOT CLAIM.

No Discord round trip has been exercised against the live platform, because that needs a
credential this repository does not have and must not have. These tests cover everything that can
be verified without one: the request shaping, the `?wait=true` that makes confirmation possible at
all, the limits, the 429 timing, the error mapping, the refusal paths, the encryption at rest and
the idempotency. The vendor round trip is not verified and nothing here implies otherwise -- the
same posture `test_vizard.py` and `test_veo.py` already take.

The four things asserted hardest, because they are the four that would be damaging to get wrong:

**A credential is never stored in plaintext.** The database column is read back raw and compared
to the secret. With no key configured, creating the destination is refused and no row appears.

**The approval gate is untouched.** A provider is only ever reached from
`publishing.publish_target`, and the existing gate tests still pass unchanged. The test here is
that a Discord publish of an unapproved target is refused by the gate, not by Discord.

**A publication is only recorded when the platform confirms it.** A response with no message id
produces a failure, not a published row, however successful the HTTP call looked.

**One item can now reach many places on one platform, and still not reach the same place twice.**
That is the whole point of 023, and both halves matter: the second is the duplicate-publication
guard that 015 was built around and that the index change had to preserve.
"""
import json
import os
import urllib.error
from io import BytesIO

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

import secrets  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, connectors, crypto, main, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import discord  # noqa: E402


def client_for(user):
    """A signed-in client for this user, through a real session row."""
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), user["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client

#: A Fernet key generated for these tests only. Not a credential: it protects nothing and
#: decrypts nothing outside this file.
TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
#: A second one, for the rotation test.
TEST_KEY_2 = "zAcsQz1i5wCKNAvtPZRgaA2TSS-fzG_4hL2Wd7mBKlo="

#: Text that passes the compliance gate, so the happy-path fixtures can reach approval. Anything
#: that fails the gate cannot be approved, which is the point.
CLEAN = ("Walk-forward testing splits historical data so a model is judged on periods it never "
         "saw. It is the most reliable defence against an overfitted backtest.")

WEBHOOK_URL = "https://discord.com/api/webhooks/123456789/abcdefghijklmnopqrstuvwxyz"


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
    q("""UPDATE organisations SET auto_publish_enabled = false,
                                  require_second_reviewer = false WHERE id = 1""")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    # A key by default, so the common case needs no setup. The tests that care about its absence
    # delete it explicitly.
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    monkeypatch.delenv("SOCIAL_SECRET_KEY_PREVIOUS", raising=False)
    monkeypatch.setenv("DISCORD_ENABLED", "true")
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user(email, role="manager", org_id=1):
    return one("""INSERT INTO users (email, name, role, org_id, password_hash)
                  VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
               (email, email.split("@")[0], role, org_id))


def acting(u):
    auth.CURRENT_USER.set(u)
    return u


@pytest.fixture
def manager():
    return acting(user("mgr@vyomquant.in", "manager"))


def org(name="Second Org", slug="second-org"):
    return one("INSERT INTO organisations (name, slug) VALUES (%s,%s) RETURNING id",
               (name, slug))["id"]


def account(platform="discord", org_id=1, external_id="bot-1", mode="webhook"):
    return one("""INSERT INTO social_accounts
                    (org_id, platform, external_id, display_name, connection_mode)
                  VALUES (%s,%s,%s,'VyomQuant Bot',%s) RETURNING *""",
               (org_id, platform, external_id, mode))


def make_destination(manager, *, platform="discord", external="555000111",
                     name="#announcements", mode="webhook", secret=WEBHOOK_URL, org_id=1,
                     account_id=None, active=True, promotional=True):
    acct = account(platform=platform, org_id=org_id) if account_id is None else None
    dest = social.create_destination(
        org_id=org_id, account_id=account_id or acct["id"], platform=platform,
        external_destination_id=external, destination_name=name, connection_mode=mode,
        secret=secret, created_by=manager["id"])
    if active:
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
        social.confirm_posting(dest["id"], org_id, manager)
        social.set_community_rules(
            dest["id"], org_id, promotional_allowed=promotional,
            requires_moderator_approval=False, min_hours_between_posts=0, rules_url="",
            guidelines="", allowed_content_types=["text", "link"])
    return social.destination(dest["id"], org_id)


# ---------------------------------------------------------------------------------------------
# a fake Discord
# ---------------------------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, payload, status=200):
        self._body = json.dumps(payload).encode() if isinstance(payload, (dict, list)) else payload
        self.status = status

    def read(self, _n=None):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class Capture:
    """Records every request urllib was asked to make, and replies from a script.

    Patching `urlopen` rather than `discord._request` is deliberate: the things most worth
    asserting about this provider are properties of the request it builds -- the `?wait=true`, the
    multipart field names, the `Authorization: Bot` header -- and a test that patches above that
    layer cannot see any of them.
    """

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, request, timeout=None):
        self.calls.append(request)
        reply = self.replies.pop(0) if self.replies else {}
        if isinstance(reply, Exception):
            raise reply
        return FakeResponse(reply)

    @property
    def last(self):
        return self.calls[-1]

    def body_of(self, index=-1):
        return self.calls[index].data or b""


def http_error(code, payload=None, headers=None):
    return urllib.error.HTTPError(
        "https://discord.com", code, "err", headers or {},
        BytesIO(json.dumps(payload or {}).encode()))


@pytest.fixture
def capture(monkeypatch):
    def install(*replies):
        cap = Capture(*replies)
        monkeypatch.setattr(discord.urllib.request, "urlopen", cap)
        return cap
    return install


# =============================================================================================
# credential encryption
# =============================================================================================

class TestCrypto:
    def test_a_credential_survives_a_round_trip(self):
        assert crypto.decrypt(crypto.encrypt(WEBHOOK_URL)) == WEBHOOK_URL

    def test_ciphertext_declares_its_scheme(self):
        """The `v1:` prefix is what lets a later scheme change avoid guessing at existing rows."""
        assert crypto.encrypt("x").startswith("v1:")

    def test_ciphertext_does_not_contain_the_plaintext(self):
        assert WEBHOOK_URL not in crypto.encrypt(WEBHOOK_URL)

    def test_encryption_is_not_deterministic(self):
        """Two encryptions of one value differ, so a column cannot be searched for a known URL."""
        assert crypto.encrypt(WEBHOOK_URL) != crypto.encrypt(WEBHOOK_URL)

    def test_no_key_means_unavailable_rather_than_plaintext(self, monkeypatch):
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        assert crypto.available() is False
        with pytest.raises(crypto.CryptoUnavailable):
            crypto.encrypt(WEBHOOK_URL)

    def test_the_unavailable_reason_names_the_variable_to_set(self, monkeypatch):
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        assert "SOCIAL_SECRET_KEY" in crypto.unavailable_reason()

    def test_a_malformed_key_is_refused_without_echoing_it(self, monkeypatch):
        monkeypatch.setenv("SOCIAL_SECRET_KEY", "not-a-fernet-key")
        with pytest.raises(crypto.CryptoUnavailable) as exc:
            crypto.encrypt("x")
        assert "not-a-fernet-key" not in str(exc.value)
        assert "SOCIAL_SECRET_KEY" in str(exc.value)

    def test_a_tampered_ciphertext_is_refused_rather_than_decrypted(self):
        """Fernet authenticates, so a flipped bit fails instead of yielding other bytes."""
        stored = crypto.encrypt(WEBHOOK_URL)
        tampered = stored[:-4] + ("AAAA" if stored[-4:] != "AAAA" else "BBBB")
        with pytest.raises(crypto.CryptoUnavailable):
            crypto.decrypt(tampered)

    def test_an_unprefixed_value_is_refused(self):
        with pytest.raises(crypto.CryptoUnavailable):
            crypto.decrypt("just-some-text")

    def test_a_value_from_another_key_is_unreadable(self, monkeypatch):
        stored = crypto.encrypt(WEBHOOK_URL)
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        with pytest.raises(crypto.CryptoUnavailable) as exc:
            crypto.decrypt(stored)
        assert "SOCIAL_SECRET_KEY_PREVIOUS" in str(exc.value)

    def test_the_rotation_window_keeps_old_rows_readable(self, monkeypatch):
        """The documented procedure: new key primary, old key previous, nothing re-encrypted yet."""
        stored = crypto.encrypt(WEBHOOK_URL)
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        monkeypatch.setenv("SOCIAL_SECRET_KEY_PREVIOUS", TEST_KEY)
        assert crypto.decrypt(stored) == WEBHOOK_URL

    def test_rotating_a_row_moves_it_onto_the_new_key(self, monkeypatch):
        stored = crypto.encrypt(WEBHOOK_URL)
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        monkeypatch.setenv("SOCIAL_SECRET_KEY_PREVIOUS", TEST_KEY)
        rotated = crypto.rotate(stored)
        # Now readable with the new key alone, which is what lets the old one be dropped.
        monkeypatch.delenv("SOCIAL_SECRET_KEY_PREVIOUS", raising=False)
        assert crypto.decrypt(rotated) == WEBHOOK_URL

    def test_an_empty_credential_is_refused(self):
        with pytest.raises(ValueError):
            crypto.encrypt("")

    def test_a_fingerprint_identifies_without_revealing(self):
        stored = crypto.encrypt(WEBHOOK_URL)
        print_ = crypto.fingerprint(stored)
        assert len(print_) == 8
        assert print_ == crypto.fingerprint(stored)
        assert WEBHOOK_URL not in print_

    def test_a_fingerprint_needs_no_key(self, monkeypatch):
        """So the accounts page renders on a host that cannot decrypt."""
        stored = crypto.encrypt(WEBHOOK_URL)
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        assert len(crypto.fingerprint(stored)) == 8


# =============================================================================================
# schema
# =============================================================================================

class TestSchema:
    def test_the_platform_only_uniqueness_is_gone(self):
        """015's UNIQUE (item_id, platform) is what blocked many destinations per platform."""
        assert one("""SELECT 1 FROM pg_indexes WHERE indexname =
                      'uq_social_targets_platform'""") is None

    def test_the_destination_aware_guard_exists(self):
        assert one("""SELECT 1 FROM pg_indexes WHERE indexname =
                      'uq_social_targets_destination'""") is not None

    @pytest.mark.parametrize("table", ["social_destinations", "social_platform_post_data",
                                       "social_account_health"])
    def test_the_new_tables_exist(self, table):
        assert one("SELECT 1 FROM information_schema.tables WHERE table_name = %s",
                   (table,)) is not None

    def test_a_target_can_name_a_destination(self):
        assert one("""SELECT 1 FROM information_schema.columns
                       WHERE table_name = 'social_platform_targets'
                         AND column_name = 'destination_id'""") is not None

    def test_one_item_reaches_two_places_on_one_platform(self, manager):
        """The requirement 023 exists for: a campaign to several channels is one item."""
        first = make_destination(manager, external="1", name="#news")
        second = social.create_destination(
            org_id=1, account_id=first["social_account_id"], platform="discord",
            external_destination_id="2", destination_name="#dev", connection_mode="webhook",
            secret=WEBHOOK_URL)
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        q("UPDATE social_platform_targets SET destination_id = %s WHERE item_id = %s",
          (first["id"], item["id"]))
        extra = one("""INSERT INTO social_platform_targets
                         (org_id, item_id, platform, destination_id, body)
                       VALUES (1,%s,'discord',%s,'other copy') RETURNING id""",
                    (item["id"], second["id"]))
        assert extra is not None

    def test_the_same_place_cannot_be_targeted_twice(self, manager):
        """The duplicate-publication guard 015 relied on, preserved through the index change."""
        dest = make_destination(manager)
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        q("UPDATE social_platform_targets SET destination_id = %s WHERE item_id = %s",
          (dest["id"], item["id"]))
        import psycopg
        with pytest.raises(psycopg.errors.UniqueViolation):
            q("""INSERT INTO social_platform_targets
                   (org_id, item_id, platform, destination_id, body)
                 VALUES (1,%s,'discord',%s,'dup')""", (item["id"], dest["id"]))

    def test_two_destinationless_targets_on_one_platform_are_still_refused(self, manager):
        """COALESCE in the index: without it, NULLs would not compare equal and the pre-023
        rows would silently lose the guard entirely."""
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        import psycopg
        with pytest.raises(psycopg.errors.UniqueViolation):
            q("""INSERT INTO social_platform_targets (org_id, item_id, platform, body)
                 VALUES (1,%s,'discord','dup')""", (item["id"],))


# =============================================================================================
# destinations
# =============================================================================================

class TestDestinations:
    def test_a_secret_is_encrypted_in_the_column(self, manager):
        dest = make_destination(manager)
        raw = one("SELECT secret_ciphertext FROM social_destinations WHERE id = %s",
                  (dest["id"],))
        assert WEBHOOK_URL not in raw["secret_ciphertext"]
        assert raw["secret_ciphertext"].startswith("v1:")
        assert social.destination_secret(dest) == WEBHOOK_URL

    def test_without_a_key_the_destination_is_refused_and_not_created(self, manager, monkeypatch):
        """Refusing is the correct outcome: the alternative is a plaintext credential."""
        acct = account()
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        with pytest.raises(crypto.CryptoUnavailable):
            social.create_destination(
                org_id=1, account_id=acct["id"], platform="discord",
                external_destination_id="9", secret=WEBHOOK_URL)
        assert q("SELECT id FROM social_destinations") == []

    def test_a_destination_without_a_secret_needs_no_key(self, manager, monkeypatch):
        """Bot-mode destinations carry no per-destination secret, so they still connect."""
        acct = account(mode="bot")
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        dest = social.create_destination(
            org_id=1, account_id=acct["id"], platform="discord",
            external_destination_id="9", connection_mode="bot", secret=None)
        assert dest["secret_ciphertext"] is None

    def test_another_organisations_account_is_refused(self, manager):
        other = org()
        foreign = account(org_id=other, external_id="other-bot")
        with pytest.raises(ValueError, match="does not belong"):
            social.create_destination(
                org_id=1, account_id=foreign["id"], platform="discord",
                external_destination_id="7")

    def test_a_platform_mismatch_is_refused(self, manager):
        acct = account(platform="telegram", external_id="tg-1")
        with pytest.raises(ValueError, match="telegram"):
            social.create_destination(
                org_id=1, account_id=acct["id"], platform="discord",
                external_destination_id="7")

    def test_an_empty_identifier_is_refused(self, manager):
        acct = account()
        with pytest.raises(ValueError, match="identifier"):
            social.create_destination(org_id=1, account_id=acct["id"], platform="discord",
                                      external_destination_id="   ")

    def test_a_destination_is_not_readable_from_another_organisation(self, manager):
        dest = make_destination(manager)
        assert social.destination(dest["id"], org()) is None

    def test_listing_is_scoped_to_the_organisation(self, manager):
        make_destination(manager)
        assert social.list_destinations(1) != []
        assert social.list_destinations(org()) == []

    def test_a_reconnect_keeps_the_stored_secret_when_none_is_supplied(self, manager):
        dest = make_destination(manager)
        before = one("SELECT secret_ciphertext FROM social_destinations WHERE id = %s",
                     (dest["id"],))["secret_ciphertext"]
        social.create_destination(
            org_id=1, account_id=dest["social_account_id"], platform="discord",
            external_destination_id=dest["external_destination_id"],
            destination_name="#renamed", secret=None)
        after = one("SELECT secret_ciphertext, destination_name FROM social_destinations "
                    "WHERE id = %s", (dest["id"],))
        assert after["secret_ciphertext"] == before
        assert after["destination_name"] == "#renamed"

    def test_a_reconnect_returns_the_destination_to_unverified(self, manager):
        """The place may be the same; the permission is not known to be."""
        dest = make_destination(manager)
        assert dest["status"] == "active"
        social.create_destination(
            org_id=1, account_id=dest["social_account_id"], platform="discord",
            external_destination_id=dest["external_destination_id"])
        assert social.destination(dest["id"], 1)["status"] == "unverified"

    def test_a_new_destination_starts_unverified(self, manager):
        acct = account()
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="discord",
                                         external_destination_id="3", secret=WEBHOOK_URL)
        assert dest["status"] == "unverified"
        assert dest["posting_confirmed_at"] is None

    def test_confirmation_records_who_and_when(self, manager):
        acct = account()
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="discord",
                                         external_destination_id="3", secret=WEBHOOK_URL)
        confirmed = social.confirm_posting(dest["id"], 1, manager, note="Mods said yes")
        assert confirmed["posting_confirmed_by"] == manager["id"]
        assert confirmed["posting_confirmed_at"] is not None
        assert "Mods said yes" in confirmed["guidelines"]

    def test_confirmation_is_refused_across_organisations(self, manager):
        dest = make_destination(manager)
        with pytest.raises(ValueError, match="does not belong"):
            social.confirm_posting(dest["id"], org(), manager)


class TestDestinationGates:
    def test_an_unverified_destination_is_blocked(self, manager):
        dest = make_destination(manager, active=False)
        assert "unverified" in social.destination_block(dest)

    def test_an_unconfirmed_destination_is_blocked(self, manager):
        acct = account()
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="discord",
                                         external_destination_id="3", secret=WEBHOOK_URL)
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
        blocked = social.destination_block(social.destination(dest["id"], 1))
        assert "confirmed" in blocked
        assert "Membership of a community is not permission" in blocked

    def test_a_community_that_forbids_promotion_blocks_a_promotional_post(self, manager):
        dest = make_destination(manager, promotional=False)
        assert "promotional" in social.destination_block(dest, promotional=True)

    def test_the_same_community_still_takes_a_non_promotional_post(self, manager):
        dest = make_destination(manager, promotional=False)
        assert social.destination_block(dest, promotional=False) == ""

    def test_a_confirmed_active_destination_is_not_blocked(self, manager):
        assert social.destination_block(make_destination(manager)) == ""

    def test_the_frequency_window_blocks_and_names_the_next_slot(self, manager):
        dest = make_destination(manager)
        social.set_community_rules(dest["id"], 1, promotional_allowed=True,
                                   requires_moderator_approval=False,
                                   min_hours_between_posts=24, rules_url="", guidelines="",
                                   allowed_content_types=[])
        q("UPDATE social_destinations SET last_posted_at = now() - interval '2 hours' "
          "WHERE id = %s", (dest["id"],))
        blocked = social.destination_block(social.destination(dest["id"], 1))
        assert "every 24h" in blocked

    def test_the_frequency_window_clears_once_elapsed(self, manager):
        dest = make_destination(manager)
        social.set_community_rules(dest["id"], 1, promotional_allowed=True,
                                   requires_moderator_approval=False,
                                   min_hours_between_posts=24, rules_url="", guidelines="",
                                   allowed_content_types=[])
        q("UPDATE social_destinations SET last_posted_at = now() - interval '48 hours' "
          "WHERE id = %s", (dest["id"],))
        assert social.destination_block(social.destination(dest["id"], 1)) == ""

    def test_marking_posted_advances_the_clock(self, manager):
        dest = make_destination(manager)
        assert dest["last_posted_at"] is None
        social.mark_posted(dest["id"])
        assert social.destination(dest["id"], 1)["last_posted_at"] is not None


class TestAntiSpam:
    def _published(self, manager, dest, body, platform="discord"):
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=body,
                                      platforms=[platform])
        q("""UPDATE social_platform_targets
                SET destination_id = %s, status = 'published', published_at = now(), body = %s
              WHERE item_id = %s""", (dest["id"], body, item["id"]))
        return item

    def test_the_same_text_twice_to_one_community_is_refused(self, manager):
        dest = make_destination(manager)
        self._published(manager, dest, CLEAN)
        assert "already published" in social.duplicate_block(1, dest, CLEAN)

    def test_whitespace_changes_do_not_defeat_the_check(self, manager):
        dest = make_destination(manager)
        self._published(manager, dest, CLEAN)
        assert social.duplicate_block(1, dest, "  " + CLEAN.replace(" ", "  ")) != ""

    def test_mass_cross_posting_the_same_text_is_refused(self, manager):
        """Part 4.4: substantially similar promotional content across communities.

        Reddit, because the rule is about communities that did not ask for the same promotional
        text. It was written against two Discord channels, which read as a cross-posting case but
        is not one: those are the organisation's own channels, and the rule no longer applies to
        them. See `test_one_post_may_reach_several_owned_channels`.
        """
        first = make_destination(manager, platform="reddit", mode="api",
                                 external="1", name="r/news", secret="")
        second = social.create_destination(
            org_id=1, account_id=first["social_account_id"], platform="reddit",
            external_destination_id="2", destination_name="r/dev", connection_mode="api")
        self._published(manager, first, CLEAN, platform="reddit")
        blocked = social.duplicate_block(1, social.destination(second["id"], 1), CLEAN)
        assert "mass cross-posting" in blocked
        assert "r/news" in blocked

    def test_one_post_may_reach_several_owned_channels(self, manager):
        """A Discord server's channels are the organisation's own, so one announcement to
        several of them is publishing rather than cross-posting.

        The behaviour an operator asked for directly: select the channels after writing the post
        and have it reach all of them. Under the old rule the first channel published and the
        rest were parked as `blocked`.
        """
        first = make_destination(manager, external="1", name="#announcements")
        second = social.create_destination(
            org_id=1, account_id=first["social_account_id"], platform="discord",
            external_destination_id="2", destination_name="#product", secret=WEBHOOK_URL)
        self._published(manager, first, CLEAN)
        assert social.duplicate_block(1, social.destination(second["id"], 1), CLEAN) == ""

    def test_the_same_text_twice_to_one_owned_channel_is_still_refused(self, manager):
        """The carve-out is only cross-destination. A double publish to one channel is a mistake
        on every platform and stays blocked."""
        dest = make_destination(manager, external="1", name="#announcements")
        self._published(manager, dest, CLEAN)
        assert "already published" in social.duplicate_block(1, dest, CLEAN)

    def test_different_text_per_community_is_allowed(self, manager):
        first = make_destination(manager, external="1", name="#news")
        second = social.create_destination(
            org_id=1, account_id=first["social_account_id"], platform="discord",
            external_destination_id="2", destination_name="#dev", secret=WEBHOOK_URL)
        self._published(manager, first, CLEAN)
        other = "A different explanation, written for this channel's own audience and topic."
        assert social.duplicate_block(1, social.destination(second["id"], 1), other) == ""

    def test_another_organisations_history_is_invisible(self, manager):
        dest = make_destination(manager)
        self._published(manager, dest, CLEAN)
        # The same text, checked for a destination in a different organisation, is not a
        # duplicate: one organisation's publishing history must not constrain another's.
        assert social.duplicate_block(org(), dest, CLEAN) == ""


# =============================================================================================
# the provider registry
# =============================================================================================

class TestRegistry:
    def test_registration_is_idempotent(self):
        first = social.register()
        second = social.register()
        assert first == second
        assert len(social.PROVIDERS) == len(set(social.PROVIDERS))

    def test_discord_is_described_even_when_switched_off(self, monkeypatch):
        """The dashboard must be able to say what a disabled platform needs."""
        monkeypatch.setenv("DISCORD_ENABLED", "false")
        social.register()
        assert "discord" in social.PROVIDERS
        assert "discord" not in publishing.CONNECTORS

    def test_a_disabled_platform_is_not_publishable(self, monkeypatch):
        monkeypatch.setenv("DISCORD_ENABLED", "false")
        social.register()
        assert social.readiness("discord").ok is False
        assert "DISCORD_ENABLED" in social.readiness("discord").detail

    def test_an_enabled_platform_is_wired_into_the_gate(self):
        social.register()
        assert publishing.CONNECTORS.get("discord") is discord.publish

    def test_readiness_falls_through_to_the_existing_connectors(self, monkeypatch):
        """One function for every platform, whichever layer implements it."""
        monkeypatch.delenv("TELEGRAM_PUBLISH_ENABLED", raising=False)
        assert social.readiness("telegram").ok is False
        assert "TELEGRAM_PUBLISH_ENABLED" in social.readiness("telegram").detail

    def test_an_unknown_platform_reports_rather_than_raising(self):
        assert social.readiness("myspace").ok is False

    def test_discord_without_an_encryption_key_is_not_ready(self, monkeypatch):
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        assert discord.readiness().ok is False
        assert "SOCIAL_SECRET_KEY" in discord.readiness().detail

    def test_the_active_mode_is_reported(self, monkeypatch):
        assert discord.mode() == "webhook"
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        assert discord.mode() == "bot+webhook"
        monkeypatch.setenv("DISCORD_ENABLED", "false")
        assert discord.mode() == "disabled"


# =============================================================================================
# Discord verification
# =============================================================================================

class TestDiscordVerify:
    def test_a_resolvable_webhook_becomes_active(self, manager, capture):
        dest = make_destination(manager, active=False)
        capture({"id": "1", "name": "announcements", "channel_id": "555", "guild_id": "999"})
        verdict = discord.verify(dest)
        assert verdict.status == "active"
        assert verdict.metadata["channel_id"] == "555"
        assert verdict.metadata["guild_id"] == "999"

    def test_verification_stores_the_verdict_and_a_health_row(self, manager, capture):
        dest = make_destination(manager, active=False)
        capture({"id": "1", "name": "a", "channel_id": "555", "guild_id": "999"})
        social.register()
        social.verify_destination(dest["id"], 1)
        assert social.destination(dest["id"], 1)["status"] == "active"
        health = one("""SELECT * FROM social_account_health WHERE account_id = %s
                         ORDER BY checked_at DESC LIMIT 1""", (dest["social_account_id"],))
        assert health["health_status"] == "healthy"

    def test_a_deleted_webhook_reports_needing_permission(self, manager, capture):
        dest = make_destination(manager, active=False)
        capture(http_error(404))
        verdict = discord.verify(dest)
        assert verdict.status == "needs_permission"
        assert "deleted" in verdict.detail

    def test_a_bad_verdict_is_still_recorded(self, manager, capture):
        """'needs_permission' with the platform's own words is the most useful thing to show."""
        dest = make_destination(manager, active=False)
        capture(http_error(403))
        social.register()
        social.verify_destination(dest["id"], 1)
        row = social.destination(dest["id"], 1)
        assert row["status"] == "needs_permission"
        health = one("""SELECT health_status FROM social_account_health
                         WHERE account_id = %s ORDER BY checked_at DESC LIMIT 1""",
                     (dest["social_account_id"],))
        assert health["health_status"] == "degraded"

    def test_bot_mode_without_a_token_reports_the_missing_variable(self, manager):
        dest = make_destination(manager, mode="bot", secret=None, active=False)
        verdict = discord.verify(dest)
        assert verdict.status == "needs_permission"
        assert "DISCORD_BOT_TOKEN" in verdict.detail

    def test_bot_mode_checks_the_channel_and_explains_a_refusal(self, manager, capture,
                                                                monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-token")
        dest = make_destination(manager, mode="bot", secret=None, active=False)
        capture(http_error(403))
        verdict = discord.verify(dest)
        assert verdict.status == "needs_permission"
        assert "Send Messages" in verdict.detail

    def test_bot_mode_sends_a_bot_authorisation_header(self, manager, capture, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-token")
        dest = make_destination(manager, mode="bot", secret=None, active=False)
        cap = capture({"id": "555", "name": "general", "guild_id": "999"})
        discord.verify(dest)
        assert cap.last.get_header("Authorization") == "Bot bot-token"

    def test_a_rate_limit_during_verification_leaves_it_unverified(self, manager, capture):
        """Unverified rather than broken: nothing is known about the permission yet."""
        dest = make_destination(manager, active=False)
        capture(http_error(429, {"retry_after": 3}))
        assert discord.verify(dest).status == "unverified"

    def test_verification_is_refused_when_discord_is_off(self, manager, monkeypatch):
        monkeypatch.setenv("DISCORD_ENABLED", "false")
        assert discord.verify(make_destination(manager)).status == "disabled"

    def test_a_platform_without_a_verifier_is_not_claimed_as_verified(self, manager):
        """An honest no-op: status stays as recorded rather than becoming 'active'.

        YouTube is the example, and it is a durable one: it is in `media.PLATFORM_SPECS` but has
        no provider in `social/` and is not going to get one here, because it needs an
        interactive OAuth consent screen and a redirect URI, which `connectors.py` records as
        separate work.

        This test used Telegram, then Reddit, and both started failing as those platforms gained
        verifiers -- failing for the right reason each time, but needing an edit. A platform
        that is deliberately out of scope does not have that problem.
        """
        acct = account(platform="youtube", external_id="UC_vyomquant")
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="youtube",
                                         external_destination_id="UC_vyomquant")
        social.register()
        assert social.provider_for("youtube") is None
        verdict = social.verify_destination(dest["id"], 1)
        assert verdict.status == "unverified"
        assert "cannot check" in verdict.detail


# =============================================================================================
# Discord publishing
# =============================================================================================

def approved_target(manager, dest, *, body=CLEAN, platform="discord"):
    """An item approved and pointed at a destination, ready for the publish path."""
    item = publishing.create_item(org_id=1, creator=manager, title="Launch", body=body,
                                  platforms=[platform])
    q("""UPDATE social_platform_targets
            SET destination_id = %s, account_id = %s, status = 'approved', body = %s
          WHERE item_id = %s""",
      (dest["id"], dest["social_account_id"], body, item["id"]))
    return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))


class TestDiscordPublish:
    def test_a_webhook_post_asks_discord_to_return_the_message(self, manager, capture):
        """Without ?wait=true Discord returns 204 and no publication could ever be confirmed."""
        dest = make_destination(manager)
        cap = capture({"id": "777", "channel_id": "555", "guild_id": "999"})
        result = discord.publish(approved_target(manager, dest), dest)
        assert "wait=true" in cap.last.full_url
        assert result["external_post_id"] == "777"

    def test_the_published_url_is_built_from_the_guild_and_channel(self, manager, capture):
        dest = make_destination(manager)
        capture({"id": "777", "channel_id": "555", "guild_id": "999"})
        result = discord.publish(approved_target(manager, dest), dest)
        assert result["external_url"] == "https://discord.com/channels/999/555/777"

    def test_the_body_is_sent_as_the_message_content(self, manager, capture):
        dest = make_destination(manager)
        cap = capture({"id": "777", "guild_id": "9", "channel_id": "5"})
        discord.publish(approved_target(manager, dest), dest)
        assert json.loads(cap.body_of())["content"] == CLEAN

    def test_a_publication_is_recorded_for_the_target(self, manager, capture):
        dest = make_destination(manager)
        capture({"id": "777", "guild_id": "9", "channel_id": "5"})
        target = approved_target(manager, dest)
        discord.publish(target, dest)
        posts = social.posts_of(target["id"])
        assert [p["provider_post_id"] for p in posts] == ["777"]

    def test_recording_the_same_post_twice_is_a_no_op(self, manager, capture):
        """The index on (target_id, sequence) is what makes a resumed publish safe."""
        dest = make_destination(manager)
        capture({"id": "777", "guild_id": "9", "channel_id": "5"})
        target = approved_target(manager, dest)
        discord.publish(target, dest)
        assert social.record_post(target, sequence=0, provider_post_id="777") is None
        assert len(social.posts_of(target["id"])) == 1

    def test_no_message_id_is_a_failure_rather_than_a_publication(self, manager, capture):
        """Requirement 4.9: only the platform's own confirmation counts."""
        dest = make_destination(manager)
        capture({"ok": True})
        result = discord.publish(approved_target(manager, dest), dest)
        assert "external_post_id" not in result
        assert "cannot be confirmed" in result["error"]

    def test_publishing_is_refused_when_discord_is_off(self, manager, monkeypatch):
        dest = make_destination(manager)
        monkeypatch.setenv("DISCORD_ENABLED", "false")
        result = discord.publish(approved_target(manager, dest), dest)
        assert "DISCORD_ENABLED" in result["error"]
        assert "approval stands" in result["error"]

    def test_a_target_with_no_destination_is_refused_with_the_page_to_visit(self, manager):
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        result = discord.publish(target, None)
        assert "/admin/social/destinations" in result["error"]

    def test_text_over_the_limit_is_refused_rather_than_truncated(self, manager, capture):
        """Truncating would publish something no reviewer saw."""
        dest = make_destination(manager)
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET body = %s WHERE id = %s",
          ("x" * 2500, target["id"]))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        cap = capture({"id": "1"})
        result = discord.publish(target, dest)
        assert "2000" in result["error"]
        assert cap.calls == []

    def test_an_empty_post_is_refused(self, manager, capture):
        dest = make_destination(manager)
        target = approved_target(manager, dest)
        q("UPDATE social_platform_targets SET body = '' WHERE id = %s", (target["id"],))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        result = discord.publish(target, dest)
        assert "nothing to send" in result["error"]

    def test_an_embed_is_only_sent_when_asked_for(self, manager, capture):
        dest = make_destination(manager)
        cap = capture({"id": "1", "guild_id": "9", "channel_id": "5"})
        discord.publish(approved_target(manager, dest), dest)
        assert "embeds" not in json.loads(cap.body_of())

    def test_an_embed_carries_the_title_and_body(self, manager, capture):
        dest = make_destination(manager)
        target = approved_target(manager, dest)
        q("""UPDATE social_platform_targets SET options = '{"discord_embed": true}'::jsonb
              WHERE id = %s""", (target["id"],))
        target = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        cap = capture({"id": "1", "guild_id": "9", "channel_id": "5"})
        discord.publish(target, dest)
        embed = json.loads(cap.body_of())["embeds"][0]
        assert embed["title"] == "Launch"
        assert embed["description"] == CLEAN

    def test_the_webhook_display_name_is_applied_from_the_destination(self, manager, capture):
        dest = make_destination(manager)
        q("""UPDATE social_destinations
                SET metadata = '{"username": "VyomQuant Algo"}'::jsonb WHERE id = %s""",
          (dest["id"],))
        dest = social.destination(dest["id"], 1)
        cap = capture({"id": "1", "guild_id": "9", "channel_id": "5"})
        discord.publish(approved_target(manager, dest), dest)
        assert json.loads(cap.body_of())["username"] == "VyomQuant Algo"

    def test_bot_mode_posts_to_the_channel_endpoint(self, manager, capture, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "bot-token")
        dest = make_destination(manager, mode="bot", secret=None)
        cap = capture({"id": "777", "guild_id": "9", "channel_id": "555000111"})
        result = discord.publish(approved_target(manager, dest), dest)
        assert cap.last.full_url.endswith("/channels/555000111/messages")
        assert cap.last.get_header("Authorization") == "Bot bot-token"
        assert result["external_post_id"] == "777"

    def test_bot_mode_without_a_token_is_refused_before_any_call(self, manager, capture):
        dest = make_destination(manager, mode="bot", secret=None)
        cap = capture({"id": "1"})
        result = discord.publish(approved_target(manager, dest), dest)
        assert "DISCORD_BOT_TOKEN" in result["error"]
        assert cap.calls == []

    def test_a_destination_left_on_the_generic_mode_names_the_real_problem(self, manager,
                                                                           capture):
        """`api` is the model-wide default and is not a Discord route.

        The first version of this provider treated anything that was not `webhook` as bot mode,
        so a destination left on the default complained about a missing bot token -- which sent
        the operator to provision a credential they did not need.
        """
        dest = make_destination(manager, mode="api", secret=WEBHOOK_URL)
        cap = capture({"id": "1"})
        result = discord.publish(approved_target(manager, dest), dest)
        assert "'api'" in result["error"]
        assert "webhook" in result["error"]
        assert cap.calls == []

    def test_verification_says_the_same_thing_about_the_generic_mode(self, manager, capture):
        dest = make_destination(manager, mode="api", secret=WEBHOOK_URL, active=False)
        cap = capture({"id": "1"})
        verdict = discord.verify(dest)
        assert verdict.status == "needs_permission"
        assert "'api'" in verdict.detail
        assert cap.calls == []


class TestDiscordMedia:
    def _with_asset(self, manager, dest, tmp_path):
        from growth_api.app import storage
        asset = one("""INSERT INTO media_assets (org_id, kind, origin, filename, mime, bytes,
                                                 sha256, storage_key, probe)
                       VALUES (1,'image','upload','card.jpg','image/jpeg',12,'s','k','{}')
                       RETURNING id""")
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"], asset_id=asset["id"])
        q("""UPDATE social_platform_targets
                SET destination_id = %s, account_id = %s, status = 'approved', body = %s
              WHERE item_id = %s""",
          (dest["id"], dest["social_account_id"], CLEAN, item["id"]))
        return one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))

    def test_an_attachment_is_sent_as_documented_multipart(self, manager, capture, monkeypatch):
        """Discord's shape is payload_json plus files[n]; the JSON must be its own part."""
        from growth_api.app import connectors as conn
        dest = make_destination(manager)
        target = self._with_asset(manager, dest, None)
        monkeypatch.setattr(conn, "_fetch_bytes",
                            lambda asset, **kw: (b"\xff\xd8binary", "card.jpg", "image/jpeg"))
        cap = capture({"id": "777", "guild_id": "9", "channel_id": "5"})
        discord.publish(target, dest)
        body = cap.body_of()
        assert b'name="payload_json"' in body
        assert b'name="files[0]"; filename="card.jpg"' in body
        assert b"\xff\xd8binary" in body
        assert cap.last.get_header("Content-type").startswith("multipart/form-data; boundary=")

    def test_an_oversized_attachment_is_refused_with_the_real_ceiling(self, manager, capture,
                                                                      monkeypatch):
        """Permanent, so it is returned rather than raised: the file will not shrink on a retry."""
        dest = make_destination(manager)
        target = self._with_asset(manager, dest, None)
        q("UPDATE media_assets SET bytes = %s WHERE id = 1", (20 * 1024 * 1024,))
        monkeypatch.setenv("DISCORD_MAX_UPLOAD_BYTES", str(8 * 1024 * 1024))
        cap = capture({"id": "1"})
        result = discord.publish(target, dest)
        assert "8 MB" in result["error"]
        assert cap.calls == []

    def test_the_ceiling_follows_the_configured_boost_tier(self, manager, monkeypatch):
        monkeypatch.setenv("DISCORD_MAX_UPLOAD_BYTES", str(50 * 1024 * 1024))
        assert discord._max_upload_bytes() == 50 * 1024 * 1024

    def test_a_malformed_ceiling_falls_back_to_the_documented_default(self, monkeypatch):
        monkeypatch.setenv("DISCORD_MAX_UPLOAD_BYTES", "lots")
        assert discord._max_upload_bytes() == discord.DEFAULT_MAX_UPLOAD_BYTES


class TestDiscordRateLimits:
    def test_the_retry_after_comes_from_the_response_body(self, manager, capture):
        """Part 6.3: respect the platform's own timing rather than guessing at it."""
        dest = make_destination(manager)
        capture(http_error(429, {"retry_after": 7.5}))
        with pytest.raises(discord.RateLimited) as exc:
            discord.publish(approved_target(manager, dest), dest)
        assert exc.value.retry_after == 7.5

    def test_the_header_is_used_when_the_body_has_no_timing(self, manager, capture):
        dest = make_destination(manager)
        capture(http_error(429, {}, {"X-RateLimit-Reset-After": "12"}))
        with pytest.raises(discord.RateLimited) as exc:
            discord.publish(approved_target(manager, dest), dest)
        assert exc.value.retry_after == 12

    def test_a_missing_timing_never_becomes_an_immediate_retry(self, manager, capture):
        """A 429 answered instantly is how an application earns a longer ban."""
        dest = make_destination(manager)
        capture(http_error(429, {}))
        with pytest.raises(discord.RateLimited) as exc:
            discord.publish(approved_target(manager, dest), dest)
        assert exc.value.retry_after >= 1

    def test_an_absurd_timing_is_capped(self, manager, capture):
        dest = make_destination(manager)
        capture(http_error(429, {"retry_after": 99999}))
        with pytest.raises(discord.RateLimited) as exc:
            discord.publish(approved_target(manager, dest), dest)
        assert exc.value.retry_after == 900.0

    def test_a_rate_limit_is_still_a_connector_error(self, manager, capture):
        """So existing handling catches it without knowing about the subclass."""
        dest = make_destination(manager)
        capture(http_error(429, {"retry_after": 2}))
        with pytest.raises(connectors.ConnectorError):
            discord.publish(approved_target(manager, dest), dest)


class TestDiscordErrorMapping:
    @pytest.mark.parametrize("code,needle", [
        (401, "rejected the credential"),
        (403, "rejected the credential"),
        (404, "could not find"),
        (500, "refused the request"),
    ])
    def test_a_failure_is_explained_in_operator_terms(self, manager, capture, code, needle):
        dest = make_destination(manager)
        capture(http_error(code))
        with pytest.raises(connectors.ConnectorError, match=needle):
            discord.publish(approved_target(manager, dest), dest)

    def test_an_unreachable_platform_is_named_as_such(self, manager, capture):
        dest = make_destination(manager)
        capture(urllib.error.URLError("no route"))
        with pytest.raises(connectors.ConnectorError, match="could not be reached"):
            discord.publish(approved_target(manager, dest), dest)

    def test_a_non_json_reply_is_reported(self, manager, capture, monkeypatch):
        dest = make_destination(manager)
        cap = Capture(b"<html>down</html>")
        monkeypatch.setattr(discord.urllib.request, "urlopen", cap)
        with pytest.raises(connectors.ConnectorError, match="not JSON"):
            discord.publish(approved_target(manager, dest), dest)

    def test_an_unreadable_stored_webhook_is_reported_not_crashed(self, manager, monkeypatch):
        dest = make_destination(manager)
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        result = discord.publish(approved_target(manager, dest), dest)
        assert "could not be read" in result["error"]


# =============================================================================================
# the gate is unchanged
# =============================================================================================

class TestTheGateStillHolds:
    def test_an_unapproved_target_is_refused_by_the_gate_not_by_discord(self, manager, capture):
        """The provider is never reached, so no HTTP call is made at all."""
        dest = make_destination(manager)
        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        target = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("UPDATE social_platform_targets SET destination_id = %s WHERE id = %s",
          (dest["id"], target["id"]))
        social.register()
        cap = capture({"id": "1"})
        result = publishing.publish_target(target["id"])
        assert "refused" in result
        assert cap.calls == []

    def test_an_approved_target_publishes_through_the_normal_path(self, manager, capture):
        dest = make_destination(manager)
        target = approved_target(manager, dest)
        social.register()
        capture({"id": "777", "guild_id": "9", "channel_id": "5"})
        result = publishing.publish_target(target["id"])
        assert result.get("published") == "discord"
        row = one("SELECT * FROM social_platform_targets WHERE id = %s", (target["id"],))
        assert row["status"] == "published"
        assert row["external_post_id"] == "777"

    def test_a_second_publish_of_the_same_target_does_not_post_again(self, manager, capture):
        dest = make_destination(manager)
        target = approved_target(manager, dest)
        social.register()
        cap = capture({"id": "777", "guild_id": "9", "channel_id": "5"})
        publishing.publish_target(target["id"])
        publishing.publish_target(target["id"])
        assert len(cap.calls) == 1

    def test_a_failure_on_one_destination_leaves_a_sibling_published(self, manager, capture):
        """Requirement 4.8, now across two destinations on the same platform."""
        first = make_destination(manager, external="1", name="#news")
        second_row = social.create_destination(
            org_id=1, account_id=first["social_account_id"], platform="discord",
            external_destination_id="2", destination_name="#dev", connection_mode="webhook",
            secret=WEBHOOK_URL)
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (second_row["id"],))
        social.confirm_posting(second_row["id"], 1, manager)

        item = publishing.create_item(org_id=1, creator=manager, title="T", body=CLEAN,
                                      platforms=["discord"])
        good = one("SELECT * FROM social_platform_targets WHERE item_id = %s", (item["id"],))
        q("""UPDATE social_platform_targets
                SET destination_id = %s, account_id = %s, status = 'approved'
              WHERE id = %s""",
          (first["id"], first["social_account_id"], good["id"]))
        bad = one("""INSERT INTO social_platform_targets
                       (org_id, item_id, platform, destination_id, account_id, status, body)
                     VALUES (1,%s,'discord',%s,%s,'approved',%s) RETURNING *""",
                  (item["id"], second_row["id"], first["social_account_id"],
                   "other copy for this channel"))
        social.register()
        capture({"id": "777", "guild_id": "9", "channel_id": "5"}, http_error(500))

        publishing.publish_target(good["id"])
        with pytest.raises(connectors.ConnectorError):
            publishing.publish_target(bad["id"])

        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (good["id"],))["status"] == "published"
        assert one("SELECT status FROM social_platform_targets WHERE id = %s",
                   (bad["id"],))["status"] == "failed"


# =============================================================================================
# the operator surface
# =============================================================================================

class TestSurfaceRenders:
    def test_the_overview_lists_every_managed_platform(self, manager):
        page = client_for(manager).get("/admin/social").text
        for label in ("Discord", "Telegram", "Reddit", "X"):
            assert label in page

    def test_the_overview_names_the_live_route(self, manager, monkeypatch):
        monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
        assert "bot+webhook" in client_for(manager).get("/admin/social").text

    def test_a_missing_encryption_key_is_reported_on_the_overview(self, manager, monkeypatch):
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        page = client_for(manager).get("/admin/social").text
        assert "SOCIAL_SECRET_KEY" in page
        assert "never stored unencrypted" in page or "unencrypted" in page

    def test_the_accounts_page_renders_with_nothing_connected(self, manager):
        assert "No account is connected" in client_for(manager).get(
            "/admin/social/accounts").text

    def test_the_destinations_page_sends_you_to_accounts_first(self, manager):
        assert "connect one first" in client_for(manager).get(
            "/admin/social/destinations").text

    def test_a_destination_renders_its_governance_state(self, manager):
        make_destination(manager, name="#announcements")
        page = client_for(manager).get("/admin/social/destinations").text
        assert "#announcements" in page
        assert "Ready to publish to" in page

    def test_an_unconfirmed_destination_explains_itself_on_the_page(self, manager):
        acct = account()
        dest = social.create_destination(org_id=1, account_id=acct["id"], platform="discord",
                                         external_destination_id="3",
                                         connection_mode="webhook", secret=WEBHOOK_URL)
        q("UPDATE social_destinations SET status = 'active' WHERE id = %s", (dest["id"],))
        page = client_for(manager).get("/admin/social/destinations").text
        assert "Membership of a community is not permission" in page

    def test_the_nav_offers_social_publishing(self, manager):
        assert "Social publishing" in client_for(manager).get("/admin/social").text


class TestSurfaceNeverLeaksASecret:
    """Part 6.1: a stored webhook URL is never rendered in full after configuration."""

    @pytest.mark.parametrize("path", ["/admin/social", "/admin/social/accounts",
                                      "/admin/social/destinations"])
    def test_no_page_renders_the_stored_webhook(self, manager, path):
        make_destination(manager)
        page = client_for(manager).get(path).text
        assert WEBHOOK_URL not in page
        assert "abcdefghijklmnopqrstuvwxyz" not in page

    def test_a_fingerprint_is_shown_instead(self, manager):
        dest = make_destination(manager)
        stored = one("SELECT secret_ciphertext FROM social_destinations WHERE id = %s",
                     (dest["id"],))["secret_ciphertext"]
        page = client_for(manager).get("/admin/social/destinations").text
        assert crypto.fingerprint(stored) in page

    def test_the_fingerprint_survives_a_missing_key(self, manager, monkeypatch):
        """The page must render on a host that cannot decrypt."""
        make_destination(manager)
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        assert client_for(manager).get("/admin/social/destinations").status_code == 200


class TestSurfaceRoles:
    def test_storing_a_credential_needs_admin(self, manager):
        """`manager` is enough to approve a post and not enough to hold a credential."""
        acct = account()
        response = client_for(manager).post(
            "/admin/social/destinations/create",
            data={"account_id": acct["id"], "external_destination_id": "9",
                  "connection_mode": "webhook", "secret": WEBHOOK_URL},
            follow_redirects=False)
        assert response.status_code == 403
        assert q("SELECT id FROM social_destinations") == []

    def test_connecting_an_account_needs_admin(self, manager):
        response = client_for(manager).post(
            "/admin/social/accounts/connect",
            data={"platform": "discord", "external_id": "bot-9"}, follow_redirects=False)
        assert response.status_code == 403
        assert q("SELECT id FROM social_accounts") == []

    def test_an_admin_can_connect_an_account(self):
        admin = acting(user("adm@vyomquant.in", "admin"))
        response = client_for(admin).post(
            "/admin/social/accounts/connect",
            data={"platform": "discord", "external_id": "bot-9",
                  "display_name": "VyomQuant Algo", "identity_key": "vyomquant_algo"},
            follow_redirects=False)
        assert response.status_code == 303
        row = one("SELECT * FROM social_accounts WHERE external_id = 'bot-9'")
        assert row["identity_key"] == "vyomquant_algo"
        assert row["org_id"] == 1

    def test_recording_community_rules_needs_manager(self, manager):
        dest = make_destination(manager)
        editor = acting(user("ed@vyomquant.in", "editor"))
        response = client_for(editor).post(
            f"/admin/social/destinations/{dest['id']}/rules",
            data={"promotional_allowed": "1"}, follow_redirects=False)
        assert response.status_code == 403
        assert "manager role" in response.text

    def test_a_viewer_cannot_verify(self, manager):
        dest = make_destination(manager)
        viewer = acting(user("vw@vyomquant.in", "viewer"))
        assert client_for(viewer).post(
            f"/admin/social/destinations/{dest['id']}/verify",
            follow_redirects=False).status_code == 403

    def test_a_viewer_can_still_read_the_pages(self, manager):
        make_destination(manager)
        viewer = acting(user("vw@vyomquant.in", "viewer"))
        client = client_for(viewer)
        for path in ("/admin/social", "/admin/social/accounts", "/admin/social/destinations"):
            assert client.get(path).status_code == 200


class TestSurfaceWrites:
    def test_an_admin_creates_a_destination(self):
        admin = acting(user("adm@vyomquant.in", "admin"))
        acct = account()
        response = client_for(admin).post(
            "/admin/social/destinations/create",
            data={"account_id": acct["id"], "external_destination_id": "555",
                  "destination_name": "#news", "destination_type": "channel",
                  "connection_mode": "webhook", "secret": WEBHOOK_URL},
            follow_redirects=False)
        assert response.status_code == 303
        row = one("SELECT * FROM social_destinations WHERE external_destination_id = '555'")
        assert row["status"] == "unverified"
        assert WEBHOOK_URL not in (row["secret_ciphertext"] or "")

    def test_without_a_key_the_form_reports_it_and_stores_nothing(self, monkeypatch):
        admin = acting(user("adm@vyomquant.in", "admin"))
        acct = account()
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        response = client_for(admin).post(
            "/admin/social/destinations/create",
            data={"account_id": acct["id"], "external_destination_id": "555",
                  "connection_mode": "webhook", "secret": WEBHOOK_URL},
            follow_redirects=False)
        assert response.status_code == 303
        assert "SOCIAL_SECRET_KEY" in response.headers["location"]
        assert q("SELECT id FROM social_destinations") == []

    def test_another_organisations_account_is_refused_by_the_form(self):
        admin = acting(user("adm@vyomquant.in", "admin"))
        other = org()
        foreign = account(org_id=other, external_id="other-bot")
        response = client_for(admin).post(
            "/admin/social/destinations/create",
            data={"account_id": foreign["id"], "external_destination_id": "9"},
            follow_redirects=False)
        assert response.status_code == 303
        assert "does+not+belong" in response.headers["location"]
        assert q("SELECT id FROM social_destinations") == []

    def test_saving_rules_and_confirming_in_one_submission(self, manager):
        dest = make_destination(manager, active=False)
        response = client_for(manager).post(
            f"/admin/social/destinations/{dest['id']}/rules",
            data={"promotional_allowed": "1", "min_hours_between_posts": "48",
                  "rules_url": "https://reddit.com/r/x/about/rules",
                  "guidelines": "No referral links.", "content_types": ["text", "link"],
                  "confirm_posting": "1"},
            follow_redirects=False)
        assert response.status_code == 303
        row = social.destination(dest["id"], 1)
        assert row["promotional_allowed"] is True
        assert row["min_hours_between_posts"] == 48
        assert row["posting_confirmed_by"] == manager["id"]
        assert set(row["allowed_content_types"]) == {"text", "link"}

    def test_a_malformed_frequency_falls_back_to_unthrottled(self, manager):
        dest = make_destination(manager)
        client_for(manager).post(
            f"/admin/social/destinations/{dest['id']}/rules",
            data={"min_hours_between_posts": "soon"}, follow_redirects=False)
        assert social.destination(dest["id"], 1)["min_hours_between_posts"] == 0

    def test_verification_records_the_verdict_through_the_route(self, manager, capture):
        dest = make_destination(manager, active=False)
        capture({"id": "1", "name": "news", "channel_id": "555", "guild_id": "999"})
        response = client_for(manager).post(
            f"/admin/social/destinations/{dest['id']}/verify", follow_redirects=False)
        assert response.status_code == 303
        assert social.destination(dest["id"], 1)["status"] == "active"

    def test_writes_are_audited(self, manager):
        dest = make_destination(manager)
        client_for(manager).post(
            f"/admin/social/destinations/{dest['id']}/rules",
            data={"promotional_allowed": "1"}, follow_redirects=False)
        assert one("""SELECT 1 FROM audit_log WHERE action = 'social_destination_rules'""") \
            is not None
