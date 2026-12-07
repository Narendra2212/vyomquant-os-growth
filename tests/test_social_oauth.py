"""OAuth with PKCE, the `state` CSRF defence, and per-account encrypted tokens.

THE ATTACK THE `state` CHECKS EXIST FOR.

An OAuth callback is a GET that a third party can cause an operator's browser to make. Without
`state`, an attacker begins their own authorisation, then gets an admin to visit the resulting
callback URL — and *the attacker's* account is attached to this organisation. Every later
campaign publishes to it. Requirement 13.4 names this, and four refusals close it: a state this
application never issued, one already used, one expired, and one belonging to another
organisation.

Single use is asserted hardest, because a callback URL survives in browser history, in a referrer
header and in any proxy log it passed through. Replaying it must connect nothing.

THE ROTATION THAT USED TO BE A WARNING.

X issues a new refresh token on every use with `offline.access`. `connectors._x_token` could only
log that, because a process cannot write to its own environment, so a deployment worked until the
token rotated and then stopped. These tests assert the rotated value is encrypted and written
back — which is the practical reason per-account storage matters more than tidiness.
"""
import json
import os
import secrets
import urllib.parse

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, connectors, crypto, main, publishing, social  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402
from growth_api.app.social import oauth  # noqa: E402

TEST_KEY = "0rN4SgdP6tgRQ0L-6EHcwQfF-4SKi1pNLFT_s8P6RpE="
TEST_KEY_2 = "zAcsQz1i5wCKNAvtPZRgaA2TSS-fzG_4hL2Wd7mBKlo="


@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate

    migrate.run()


@pytest.fixture(autouse=True)
def clean(migrated, monkeypatch):
    q("""TRUNCATE social_oauth_states, social_post_metrics, social_account_health,
          social_platform_post_data, social_approvals, social_platform_targets,
          social_destinations, social_content_items, social_accounts, media_variants,
          media_assets, jobs, notifications, audit_log, users RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)
    monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY)
    for platform, prefix in (("x", "X"), ("reddit", "REDDIT")):
        monkeypatch.setenv(f"{prefix}_CLIENT_ID", f"{platform}-id")
        monkeypatch.setenv(f"{prefix}_CLIENT_SECRET", f"{platform}-secret")
        monkeypatch.setenv(f"{prefix}_REDIRECT_URI",
                           f"https://growth.test/admin/social/oauth/{platform}/callback")
    monkeypatch.delenv("X_REFRESH_TOKEN", raising=False)
    monkeypatch.delenv("REDDIT_REFRESH_TOKEN", raising=False)
    yield
    publishing.CONNECTORS.clear()
    social.PROVIDERS.clear()
    auth.CURRENT_USER.set(None)


def user(email="adm@vyomquant.in", role="admin", org_id=1):
    row = one("""INSERT INTO users (email, name, role, org_id, password_hash)
                 VALUES (%s,%s,%s,%s,'x') RETURNING id, email, name, role, org_id""",
              (email, email.split("@")[0], role, org_id))
    auth.CURRENT_USER.set(row)
    return row


@pytest.fixture
def admin():
    return user()


def client_for(u):
    token = secrets.token_urlsafe(32)
    q("""INSERT INTO sessions (token_hash, user_id, expires_at)
         VALUES (%s,%s, now() + interval '1 day')""", (auth._h(token), u["id"]))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client


class Http:
    """Scripted replies for `connectors._json_request`, recording every call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, *, method="GET", data=None, headers=None, timeout=30,
                 platform="platform"):
        body = {}
        if data:
            try:
                body = dict(urllib.parse.parse_qsl(data.decode()))
            except (UnicodeDecodeError, ValueError):
                body = {}
        self.calls.append({"url": url, "body": body, "headers": headers or {}})
        reply = self.replies.pop(0) if self.replies else {}
        if isinstance(reply, Exception):
            raise reply
        return reply


@pytest.fixture
def http(monkeypatch):
    def install(*replies):
        fake = Http(*replies)
        monkeypatch.setattr(connectors, "_json_request", fake)
        return fake
    return install


def tokens(refresh="refresh-1", access="access-1", scope="tweet.write users.read"):
    return {"access_token": access, "refresh_token": refresh, "scope": scope}


def identity(ident="77", handle="vyomquant_algo"):
    return {"data": {"id": ident, "username": handle}}


# =============================================================================================
# configuration
# =============================================================================================

def _no_public_url(monkeypatch):
    """Without a public https address the redirect cannot be derived, so it must be named."""
    from growth_api.app import common
    monkeypatch.delenv("GROWTH_PUBLIC_URL", raising=False)
    monkeypatch.setattr(common, "APP_URL", "")


class TestConfigured:
    def test_a_fully_configured_platform_is_ready(self):
        assert oauth.configured("x")[0] is True

    @pytest.mark.parametrize("missing", ["X_CLIENT_ID", "X_CLIENT_SECRET", "X_REDIRECT_URI"])
    def test_each_missing_variable_is_named(self, monkeypatch, missing):
        _no_public_url(monkeypatch)
        monkeypatch.delenv(missing, raising=False)
        ok, why = oauth.configured("x")
        assert ok is False
        assert missing in why

    def test_a_redirect_mismatch_is_warned_about(self, monkeypatch):
        _no_public_url(monkeypatch)
        monkeypatch.delenv("X_REDIRECT_URI", raising=False)
        assert "mismatch is rejected by the platform" in oauth.configured("x")[1]

    def test_the_redirect_defaults_from_the_public_address(self, monkeypatch):
        monkeypatch.delenv("X_REDIRECT_URI", raising=False)
        monkeypatch.setenv("GROWTH_PUBLIC_URL", "https://growth.example.com")
        assert oauth.configured("x")[0] is True
        assert oauth.redirect_uri("x") == ("https://growth.example.com/admin/social/oauth/x/"
                                           "callback")

    def test_no_encryption_key_blocks_the_flow(self, monkeypatch):
        """Tokens are stored encrypted, so a flow that could not store one is not started."""
        monkeypatch.delenv("SOCIAL_SECRET_KEY", raising=False)
        ok, why = oauth.configured("x")
        assert ok is False
        assert "SOCIAL_SECRET_KEY" in why

    def test_a_platform_without_oauth_says_so(self):
        assert oauth.configured("telegram")[0] is False


class TestBegin:
    def test_it_returns_the_platforms_authorise_url(self, admin):
        url = oauth.begin("x", org_id=1, user_id=admin["id"])
        assert url.startswith("https://x.com/i/oauth2/authorize?")

    def test_the_state_is_stored_against_the_organisation_and_person(self, admin):
        url = oauth.begin("x", org_id=1, user_id=admin["id"])
        state = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]
        row = one("SELECT * FROM social_oauth_states WHERE state = %s", (state,))
        assert row["org_id"] == 1
        assert row["started_by"] == admin["id"]
        assert row["platform"] == "x"
        assert row["used_at"] is None

    def test_every_state_is_different(self, admin):
        first = oauth.begin("x", org_id=1, user_id=admin["id"])
        second = oauth.begin("x", org_id=1, user_id=admin["id"])
        assert first != second

    def test_x_uses_pkce(self, admin):
        """X requires it, and it stops an intercepted code being redeemed by the interceptor."""
        url = oauth.begin("x", org_id=1, user_id=admin["id"])
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert params["code_challenge_method"] == ["S256"]
        assert params["code_challenge"][0]
        state = params["state"][0]
        assert one("SELECT code_verifier FROM social_oauth_states WHERE state = %s",
                   (state,))["code_verifier"]

    def test_reddit_does_not_send_pkce(self, admin):
        """Sending parameters a platform does not document is how an integration breaks later."""
        url = oauth.begin("reddit", org_id=1, user_id=admin["id"])
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        assert "code_challenge" not in params

    def test_reddit_asks_for_permanent_access(self, admin):
        """Without it the flow succeeds and the integration stops working in an hour."""
        url = oauth.begin("reddit", org_id=1, user_id=admin["id"])
        assert "duration=permanent" in url

    def test_x_asks_for_offline_access(self, admin):
        url = oauth.begin("x", org_id=1, user_id=admin["id"])
        assert "offline.access" in urllib.parse.unquote(url)

    def test_the_scopes_are_not_environment_driven(self, admin):
        """They are a property of what this application does, not of a deployment."""
        url = urllib.parse.unquote(oauth.begin("x", org_id=1, user_id=admin["id"]))
        for scope in oauth.PROVIDERS["x"]["scopes"]:
            assert scope in url

    def test_an_unconfigured_platform_refuses(self, admin, monkeypatch):
        monkeypatch.delenv("X_CLIENT_ID", raising=False)
        with pytest.raises(oauth.OAuthError):
            oauth.begin("x", org_id=1, user_id=admin["id"])


# =============================================================================================
# the state defence
# =============================================================================================

class TestStateDefence:
    def _state(self, admin, platform="x", org_id=1):
        url = oauth.begin(platform, org_id=org_id, user_id=admin["id"])
        return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]

    def test_a_valid_state_is_claimed_once(self, admin):
        state = self._state(admin)
        assert oauth.claim_state(state, org_id=1)["platform"] == "x"

    def test_a_replayed_state_is_refused(self, admin):
        """A callback URL survives in history, referrers and proxy logs."""
        state = self._state(admin)
        oauth.claim_state(state, org_id=1)
        with pytest.raises(oauth.OAuthError, match="already"):
            oauth.claim_state(state, org_id=1)

    def test_an_unknown_state_is_refused(self, admin):
        with pytest.raises(oauth.OAuthError, match="not one this application is waiting for"):
            oauth.claim_state("never-issued", org_id=1)

    def test_an_empty_state_is_refused(self, admin):
        with pytest.raises(oauth.OAuthError, match="did not return a state"):
            oauth.claim_state("", org_id=1)

    def test_an_expired_state_is_refused(self, admin):
        state = self._state(admin)
        q("""UPDATE social_oauth_states SET expires_at = now() - interval '1 minute'
              WHERE state = %s""", (state,))
        with pytest.raises(oauth.OAuthError):
            oauth.claim_state(state, org_id=1)

    def test_another_organisations_state_is_refused(self, admin):
        """The check that makes this organisation-aware rather than merely nonce-shaped."""
        state = self._state(admin)
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        with pytest.raises(oauth.OAuthError, match="different organisation"):
            oauth.claim_state(state, org_id=other["id"])

    def test_a_state_issued_for_another_platform_is_refused(self, admin, http):
        state = self._state(admin, platform="reddit")
        http(tokens(), identity())
        with pytest.raises(oauth.OAuthError, match="begun for reddit"):
            oauth.complete("x", code="c", state=state, org_id=1, user_id=admin["id"])

    def test_pruning_removes_only_finished_states(self, admin):
        live = self._state(admin)
        spent = self._state(admin)
        oauth.claim_state(spent, org_id=1)
        q("""UPDATE social_oauth_states SET used_at = now() - interval '2 hours'
              WHERE state = %s""", (spent,))
        assert oauth.prune() == 1
        assert one("SELECT 1 FROM social_oauth_states WHERE state = %s", (live,)) is not None

    def test_a_recently_spent_state_survives_so_a_replay_gets_a_clear_answer(self, admin):
        state = self._state(admin)
        oauth.claim_state(state, org_id=1)
        oauth.prune()
        with pytest.raises(oauth.OAuthError, match="already"):
            oauth.claim_state(state, org_id=1)


# =============================================================================================
# completing the flow
# =============================================================================================

class TestComplete:
    def _state(self, admin, platform="x"):
        url = oauth.begin(platform, org_id=1, user_id=admin["id"])
        return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["state"][0]

    def test_an_account_is_created_from_the_platforms_own_identity(self, admin, http):
        """Asked, not typed: a mistyped handle would attach the credential to the wrong row."""
        http(tokens(), identity(ident="77", handle="vyomquant_algo"))
        account = oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                                 user_id=admin["id"])
        assert account["external_id"] == "77"
        assert account["display_name"] == "vyomquant_algo"
        assert account["status"] == "connected"
        assert account["connection_mode"] == "oauth"

    def test_the_refresh_token_is_encrypted_in_the_column(self, admin, http):
        http(tokens(refresh="secret-refresh"), identity())
        account = oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                                 user_id=admin["id"])
        raw = one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                  (account["id"],))["token_ciphertext"]
        assert "secret-refresh" not in raw
        assert raw.startswith("v1:")
        assert crypto.decrypt(raw) == "secret-refresh"

    def test_the_granted_scopes_are_recorded(self, admin, http):
        """So a later refusal can explain which permission is missing."""
        http(tokens(scope="tweet.write users.read offline.access"), identity())
        account = oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                                 user_id=admin["id"])
        assert set(account["scopes"]) == {"tweet.write", "users.read", "offline.access"}

    def test_the_code_verifier_is_sent_for_x(self, admin, http):
        fake = http(tokens(), identity())
        oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                       user_id=admin["id"])
        assert fake.calls[0]["body"]["code_verifier"]
        assert fake.calls[0]["body"]["grant_type"] == "authorization_code"

    def test_the_client_secret_goes_in_a_header_not_a_url(self, admin, http):
        fake = http(tokens(), identity())
        oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                       user_id=admin["id"])
        assert fake.calls[0]["headers"]["Authorization"].startswith("Basic ")
        assert "x-secret" not in fake.calls[0]["url"]

    def test_reconnecting_the_same_account_updates_one_row(self, admin, http):
        http(tokens(refresh="first"), identity(), tokens(refresh="second"), identity())
        oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                       user_id=admin["id"])
        oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                       user_id=admin["id"])
        rows = q("SELECT token_ciphertext FROM social_accounts WHERE platform = 'x'")
        assert len(rows) == 1
        assert crypto.decrypt(rows[0]["token_ciphertext"]) == "second"

    def test_a_missing_code_is_refused(self, admin, http):
        fake = http(tokens(), identity())
        with pytest.raises(oauth.OAuthError, match="declined"):
            oauth.complete("x", code="", state=self._state(admin), org_id=1,
                           user_id=admin["id"])
        assert fake.calls == []

    def test_no_refresh_token_is_refused_with_the_reason(self, admin, http):
        """An access-token-only connection stops working within the hour."""
        http({"access_token": "a"}, identity())
        with pytest.raises(oauth.OAuthError, match="offline.access"):
            oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                           user_id=admin["id"])
        assert q("SELECT id FROM social_accounts") == []

    def test_reddit_gets_its_own_explanation(self, admin, http):
        http({"access_token": "a"}, {"name": "vq"})
        with pytest.raises(oauth.OAuthError, match="duration=permanent"):
            oauth.complete("reddit", code="c", state=self._state(admin, "reddit"), org_id=1,
                           user_id=admin["id"])

    def test_reddit_identity_is_read_from_the_flat_object(self, admin, http):
        """Reddit returns the user directly where X nests it under `data`."""
        http({"access_token": "a", "refresh_token": "r", "scope": "identity submit"},
             {"id": "t2_abc", "name": "vyomquant"})
        account = oauth.complete("reddit", code="c", state=self._state(admin, "reddit"),
                                 org_id=1, user_id=admin["id"])
        assert account["external_id"] == "t2_abc"
        assert account["display_name"] == "vyomquant"

    def test_a_failed_exchange_stores_nothing(self, admin, http):
        http(connectors.ConnectorError("OAuth rejected the credential (HTTP 401)."))
        with pytest.raises(oauth.OAuthError, match="could not be exchanged"):
            oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                           user_id=admin["id"])
        assert q("SELECT id FROM social_accounts") == []

    def test_an_unreadable_identity_stores_nothing(self, admin, http):
        """A token whose owner is unknown is a token attached to the wrong row."""
        http(tokens(), connectors.ConnectorError("users/me failed"))
        with pytest.raises(oauth.OAuthError, match="account it belongs to could not be read"):
            oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                           user_id=admin["id"])
        assert q("SELECT id FROM social_accounts") == []

    def test_an_identity_without_an_id_stores_nothing(self, admin, http):
        http(tokens(), {"data": {}})
        with pytest.raises(oauth.OAuthError, match="did not report an account id"):
            oauth.complete("x", code="c", state=self._state(admin), org_id=1,
                           user_id=admin["id"])


# =============================================================================================
# using and rotating a stored token
# =============================================================================================

class TestAccessToken:
    def _account(self, refresh="refresh-1", platform="x"):
        return one("""INSERT INTO social_accounts
                        (org_id, platform, external_id, display_name, status,
                         token_ciphertext, connection_mode)
                      VALUES (1,%s,'77','VQ','connected',%s,'oauth') RETURNING *""",
                   (platform, crypto.encrypt(refresh)))

    def test_it_refreshes_from_the_stored_token(self, admin, http):
        fake = http({"access_token": "fresh"})
        assert oauth.access_token(self._account()) == "fresh"
        assert fake.calls[0]["body"]["grant_type"] == "refresh_token"
        assert fake.calls[0]["body"]["refresh_token"] == "refresh-1"

    def test_a_rotated_refresh_token_is_stored(self, admin, http):
        """The failure that used to be a log warning and then a dead integration."""
        account = self._account(refresh="old")
        http({"access_token": "fresh", "refresh_token": "rotated"})
        oauth.access_token(account)
        stored = one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                     (account["id"],))["token_ciphertext"]
        assert crypto.decrypt(stored) == "rotated"

    def test_an_unchanged_refresh_token_is_not_rewritten(self, admin, http):
        account = self._account(refresh="same")
        before = one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                     (account["id"],))["token_ciphertext"]
        http({"access_token": "fresh", "refresh_token": "same"})
        oauth.access_token(account)
        assert one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                   (account["id"],))["token_ciphertext"] == before

    def test_a_rejected_token_marks_the_account_for_reconnection(self, admin, http):
        account = self._account()
        http(connectors.ConnectorError("OAuth rejected the credential (HTTP 400)."))
        with pytest.raises(oauth.OAuthError, match="needing reconnection"):
            oauth.access_token(account)
        row = one("SELECT status, last_error FROM social_accounts WHERE id = %s",
                  (account["id"],))
        assert row["status"] == "needs_reauth"
        assert "400" in row["last_error"]

    def test_an_account_with_no_token_is_refused(self, admin):
        account = one("""INSERT INTO social_accounts
                           (org_id, platform, external_id, display_name, status)
                         VALUES (1,'x','77','VQ','connected') RETURNING *""")
        with pytest.raises(oauth.OAuthError, match="No stored token"):
            oauth.access_token(account)

    def test_an_unreadable_token_is_reported(self, admin, monkeypatch):
        account = self._account()
        monkeypatch.setenv("SOCIAL_SECRET_KEY", TEST_KEY_2)
        with pytest.raises(oauth.OAuthError, match="could not be read"):
            oauth.access_token(account)


class TestTokenFallback:
    def test_a_stored_token_is_preferred(self, admin, http):
        one("""INSERT INTO social_accounts
                 (org_id, platform, external_id, display_name, status, token_ciphertext,
                  connection_mode)
               VALUES (1,'x','77','VQ','connected',%s,'oauth')""",
            (crypto.encrypt("stored-refresh"),))
        http({"access_token": "from-store"})
        assert oauth.token_for(1, "x") == "from-store"

    def test_no_stored_token_returns_none_so_the_environment_can_be_used(self, admin):
        """The fallback is what keeps an existing deployment working after this lands."""
        assert oauth.token_for(1, "x") is None

    def test_an_unusable_stored_token_returns_none_rather_than_raising(self, admin, http):
        one("""INSERT INTO social_accounts
                 (org_id, platform, external_id, display_name, status, token_ciphertext,
                  connection_mode)
               VALUES (1,'x','77','VQ','connected',%s,'oauth')""",
            (crypto.encrypt("stored-refresh"),))
        http(connectors.ConnectorError("rejected"))
        assert oauth.token_for(1, "x") is None

    def test_another_organisations_token_is_never_used(self, admin, http):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        one("""INSERT INTO social_accounts
                 (org_id, platform, external_id, display_name, status, token_ciphertext,
                  connection_mode)
               VALUES (%s,'x','99','Theirs','connected',%s,'oauth')""",
            (other["id"], crypto.encrypt("theirs")))
        assert oauth.token_for(1, "x") is None

    def test_the_x_connector_prefers_the_stored_token(self, admin, http):
        one("""INSERT INTO social_accounts
                 (org_id, platform, external_id, display_name, status, token_ciphertext,
                  connection_mode)
               VALUES (1,'x','77','VQ','connected',%s,'oauth')""",
            (crypto.encrypt("stored"),))
        http({"access_token": "from-store"})
        assert connectors._x_token(1) == "from-store"

    def test_the_x_connector_falls_back_to_the_environment(self, admin, http, monkeypatch):
        monkeypatch.setenv("X_REFRESH_TOKEN", "env-refresh")
        fake = http({"access_token": "from-env"})
        assert connectors._x_token(1) == "from-env"
        assert fake.calls[0]["body"]["refresh_token"] == "env-refresh"


class TestDisconnect:
    def test_it_forgets_the_token(self, admin):
        account = one("""INSERT INTO social_accounts
                           (org_id, platform, external_id, display_name, status,
                            token_ciphertext, scopes, connection_mode)
                         VALUES (1,'x','77','VQ','connected',%s,'{tweet.write}','oauth')
                         RETURNING *""", (crypto.encrypt("r"),))
        assert oauth.disconnect(account["id"], 1) is True
        row = one("SELECT * FROM social_accounts WHERE id = %s", (account["id"],))
        assert row["token_ciphertext"] is None
        assert row["status"] == "disconnected"
        assert row["scopes"] == []

    def test_another_organisations_account_is_untouched(self, admin):
        other = one("INSERT INTO organisations (name, slug) VALUES ('O','o') RETURNING id")
        account = one("""INSERT INTO social_accounts
                           (org_id, platform, external_id, display_name, status,
                            token_ciphertext)
                         VALUES (%s,'x','99','Theirs','connected',%s) RETURNING *""",
                      (other["id"], crypto.encrypt("r")))
        assert oauth.disconnect(account["id"], 1) is False
        assert one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                   (account["id"],))["token_ciphertext"] is not None


# =============================================================================================
# the routes
# =============================================================================================

class TestRoutes:
    def test_start_redirects_to_the_platform(self, admin):
        response = client_for(admin).post("/admin/social/oauth/x/start",
                                          follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"].startswith("https://x.com/i/oauth2/authorize?")

    def test_start_reports_a_missing_variable_instead_of_redirecting(self, admin, monkeypatch):
        monkeypatch.delenv("X_CLIENT_ID", raising=False)
        response = client_for(admin).post("/admin/social/oauth/x/start",
                                          follow_redirects=False)
        assert "/admin/social/accounts?error=" in response.headers["location"]

    def test_a_manager_cannot_start_a_flow(self, admin):
        """It ends with a credential being stored, so it is `admin`."""
        manager = user("mgr@vyomquant.in", "manager")
        assert client_for(manager).post("/admin/social/oauth/x/start",
                                        follow_redirects=False).status_code == 403

    def test_the_callback_connects_and_redirects_to_the_account(self, admin, http):
        start = client_for(admin).post("/admin/social/oauth/x/start", follow_redirects=False)
        state = urllib.parse.parse_qs(
            urllib.parse.urlsplit(start.headers["location"]).query)["state"][0]
        http(tokens(), identity())
        response = client_for(admin).get(
            f"/admin/social/oauth/x/callback?code=c&state={state}", follow_redirects=False)
        assert response.status_code == 303
        assert "/admin/social/accounts/" in response.headers["location"]

    def test_a_forged_state_is_refused_without_an_exchange(self, admin, http):
        """The CSRF attack, refused."""
        fake = http(tokens(), identity())
        page = client_for(admin).get(
            "/admin/social/oauth/x/callback?code=attacker&state=forged").text
        assert "Connection refused" in page
        assert fake.calls == []
        assert q("SELECT id FROM social_accounts") == []

    def test_a_platform_error_is_reported_without_an_exchange(self, admin, http):
        fake = http(tokens())
        page = client_for(admin).get(
            "/admin/social/oauth/x/callback?error=access_denied"
            "&error_description=User+declined").text
        assert "declined" in page
        assert fake.calls == []

    def test_an_unauthenticated_callback_never_reaches_the_exchange(self, admin, http):
        fake = http(tokens(), identity())
        response = TestClient(main.app).get(
            "/admin/social/oauth/x/callback?code=c&state=whatever", follow_redirects=False)
        assert response.status_code in (302, 303, 401, 403)
        assert fake.calls == []

    def test_the_refusal_is_audited(self, admin, http):
        http()
        client_for(admin).get("/admin/social/oauth/x/callback?code=c&state=forged")
        assert one("SELECT 1 FROM audit_log WHERE action = 'social_oauth_refused'") is not None

    def test_disconnect_forgets_the_token(self, admin):
        account = one("""INSERT INTO social_accounts
                           (org_id, platform, external_id, display_name, status,
                            token_ciphertext)
                         VALUES (1,'x','77','VQ','connected',%s) RETURNING *""",
                      (crypto.encrypt("r"),))
        response = client_for(admin).post(
            f"/admin/social/accounts/{account['id']}/disconnect", follow_redirects=False)
        assert response.status_code == 303
        assert one("SELECT token_ciphertext FROM social_accounts WHERE id = %s",
                   (account["id"],))["token_ciphertext"] is None

    def test_the_accounts_page_offers_a_connect_button(self, admin):
        page = client_for(admin).get("/admin/social/accounts").text
        assert "/admin/social/oauth/x/start" in page
        assert "/admin/social/oauth/reddit/start" in page

    def test_the_accounts_page_explains_an_unconfigured_platform(self, admin, monkeypatch):
        """A missing button is a mystery; a stated reason is a task."""
        _no_public_url(monkeypatch)
        monkeypatch.delenv("X_REDIRECT_URI", raising=False)
        page = client_for(admin).get("/admin/social/accounts").text
        assert "X_REDIRECT_URI" in page

    def test_no_token_is_ever_rendered(self, admin, http):
        start = client_for(admin).post("/admin/social/oauth/x/start", follow_redirects=False)
        state = urllib.parse.parse_qs(
            urllib.parse.urlsplit(start.headers["location"]).query)["state"][0]
        http(tokens(refresh="super-secret-refresh"), identity())
        client_for(admin).get(f"/admin/social/oauth/x/callback?code=c&state={state}",
                              follow_redirects=False)
        account = one("SELECT id FROM social_accounts")
        page = client_for(admin).get(f"/admin/social/accounts/{account['id']}").text
        assert "super-secret-refresh" not in page
