"""OAuth 2.0 with PKCE for X and Reddit, and per-account encrypted token storage.

WHAT THIS REPLACES, AND WHY IT MATTERS MORE THAN IT LOOKS.

Until now X and Reddit authenticated with `X_REFRESH_TOKEN` and `REDDIT_REFRESH_TOKEN`: one
pasted token per *deployment*. Three consequences, all bad:

  * Two organisations on one deployment shared one posting account. There was no way to express
    "this organisation posts as @vyomquant_algo and that one does not".
  * X rotates the refresh token on every use when `offline.access` is granted, and
    `connectors._x_token` could only *warn* about that because a process cannot persist to its
    own environment. A deployment therefore worked until the token rotated and then stopped.
  * The token sat in plaintext in `.env` on the host.

Tokens now live in `social_accounts.token_ciphertext` through `crypto.py`, one per account, and
the rotation that used to be a warning is simply stored.

THE CSRF DEFENCE IS THE `state` PARAMETER, AND IT IS NOT DECORATIVE.

An OAuth callback is a GET that a third party can cause the operator's browser to make. Without
`state`, an attacker who starts their own authorisation and then tricks an admin into visiting
the resulting callback URL attaches *the attacker's* account to this organisation -- and every
subsequent campaign publishes to it. That is the whole attack, and requirement 13.4 names it.

So `state` is a random 32-byte value stored server-side against the organisation, the platform
and the person who began the flow, with a short expiry and single use. The callback refuses
anything it did not issue, anything already used, anything expired, and anything begun by a
different organisation. All four are refusals, not warnings.

PKCE, AND WHY IT IS HERE EVEN THOUGH THERE IS A CLIENT SECRET.

X requires PKCE for OAuth 2.0 apps. The `code_verifier` is stored beside the state and sent at
exchange, so an intercepted authorisation code cannot be redeemed by whoever intercepted it.
Reddit's flow does not use PKCE, so it is omitted there rather than sent and ignored -- sending
parameters a platform does not document is how a working integration breaks on their next
deployment.

WHAT IS DELIBERATELY NOT HERE.

No token is ever rendered. No token appears in a log line: both variables are in
`safe.FIRST_PARTY_SECRET_ENVS`, and the ciphertext is what this module passes around. The scopes
granted are stored on the account because requirement 2.7's "useful explanation when an account
lacks a permission" is only possible if the grant was recorded.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import urllib.parse

from .. import connectors, crypto
from ..db import one, q

log = logging.getLogger(__name__)

#: How long an authorisation may sit half-finished. Short: the operator is mid-click, and a
#: window measured in hours is a window an attacker can work in.
STATE_TTL_MINUTES = 15

#: Per-platform OAuth endpoints and the scopes each flow asks for.
#:
#: Scopes are listed here rather than in the environment because they are a property of what this
#: application *does*, not of a deployment. Asking for more than is needed is the privilege
#: creep every one of these platforms warns about; asking for fewer breaks publishing.
PROVIDERS = {
    "x": {
        "authorize": "https://x.com/i/oauth2/authorize",
        "token": "https://api.x.com/2/oauth2/token",
        "scopes": ("tweet.read", "tweet.write", "users.read", "offline.access"),
        "pkce": True,
        "client_id_env": "X_CLIENT_ID",
        "client_secret_env": "X_CLIENT_SECRET",
        "redirect_env": "X_REDIRECT_URI",
        # X identifies the account through its own endpoint after the exchange.
        "identity": "https://api.x.com/2/users/me",
    },
    "reddit": {
        "authorize": "https://www.reddit.com/api/v1/authorize",
        "token": "https://www.reddit.com/api/v1/access_token",
        "scopes": ("identity", "submit", "read", "mysubreddits"),
        "pkce": False,
        "client_id_env": "REDDIT_CLIENT_ID",
        "client_secret_env": "REDDIT_CLIENT_SECRET",
        "redirect_env": "REDDIT_REDIRECT_URI",
        "identity": "https://oauth.reddit.com/api/v1/me",
    },
    # Google, for YouTube uploads. `access_type=offline` and `prompt=consent` are what make
    # Google return a refresh token (it omits one on a repeat consent otherwise). Google accepts
    # the client credentials as HTTP Basic, so `_exchange` needs no special case.
    "youtube": {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "scopes": ("https://www.googleapis.com/auth/youtube.upload",
                   "https://www.googleapis.com/auth/youtube.readonly"),
        "pkce": True,
        "client_id_env": "YOUTUBE_CLIENT_ID",
        "client_secret_env": "YOUTUBE_CLIENT_SECRET",
        "redirect_env": "YOUTUBE_REDIRECT_URI",
        "identity": "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true",
        "extra": {"access_type": "offline", "prompt": "consent",
                  "include_granted_scopes": "true"},
    },
    # TikTok Login Kit v2. Three differences from the others, all documented by TikTok: the
    # client id parameter is `client_key`, scopes are comma-separated, and the client
    # credentials travel in the form body rather than as HTTP Basic.
    "tiktok": {
        "authorize": "https://www.tiktok.com/v2/auth/authorize/",
        "token": "https://open.tiktokapis.com/v2/oauth/token/",
        "scopes": ("user.info.basic", "video.publish", "video.upload"),
        "pkce": False,
        "client_id_env": "TIKTOK_CLIENT_KEY",
        "client_secret_env": "TIKTOK_CLIENT_SECRET",
        "redirect_env": "TIKTOK_REDIRECT_URI",
        "identity": "https://open.tiktokapis.com/v2/user/info/?fields=open_id,display_name",
        "client_param": "client_key",
        "scope_sep": ",",
        "token_auth": "body",
    },
    # Pinterest API v5. Comma-separated scopes; HTTP Basic at the token endpoint like X.
    "pinterest": {
        "authorize": "https://www.pinterest.com/oauth/",
        "token": "https://api.pinterest.com/v5/oauth/token",
        "scopes": ("user_accounts:read", "boards:read", "pins:read", "pins:write"),
        "pkce": False,
        "client_id_env": "PINTEREST_CLIENT_ID",
        "client_secret_env": "PINTEREST_CLIENT_SECRET",
        "redirect_env": "PINTEREST_REDIRECT_URI",
        "identity": "https://api.pinterest.com/v5/user_account",
        "scope_sep": ",",
    },
}


def _client_fields(spec: dict) -> tuple[dict, dict]:
    """(extra form fields, extra headers) that authenticate the client at the token endpoint."""
    client_id = connectors._env(spec["client_id_env"])
    secret = connectors._env(spec["client_secret_env"])
    if spec.get("token_auth") == "body":
        return {spec.get("client_param", "client_id"): client_id, "client_secret": secret}, {}
    pair = f"{client_id}:{secret}".encode()
    return {}, {"Authorization": "Basic " + base64.b64encode(pair).decode()}


def redirect_uri(platform: str) -> str:
    """The callback URL: the explicit `<PLATFORM>_REDIRECT_URI`, else derived from the public
    address, so setting GROWTH_PUBLIC_URL once is enough for every platform."""
    spec = PROVIDERS[platform]
    explicit = connectors._env(spec["redirect_env"])
    if explicit:
        return explicit
    from ..common import APP_URL
    base = (connectors._env("GROWTH_PUBLIC_URL") or APP_URL or "").rstrip("/")
    return f"{base}/admin/social/oauth/{platform}/callback" if base.startswith("https://") else ""


class OAuthError(RuntimeError):
    """A flow could not be started or completed. The message names the next step and no secret."""


def configured(platform: str) -> tuple[bool, str]:
    """Whether an OAuth flow can be started, and what is missing when it cannot."""
    spec = PROVIDERS.get(platform)
    if spec is None:
        return False, f"{platform} does not use OAuth in this application."
    missing = [spec[key] for key in ("client_id_env", "client_secret_env")
               if not connectors._env(spec[key])]
    if not redirect_uri(platform):
        missing.append(f"{spec['redirect_env']} (or GROWTH_PUBLIC_URL)")
    if missing:
        return False, (f"{', '.join(missing)} not set. Register the app with {platform} and set "
                       f"its redirect URI to match exactly -- a mismatch is rejected by the "
                       f"platform before this application sees the request.")
    if not crypto.available():
        return False, ("Tokens are stored encrypted and no encryption key is configured. "
                       + crypto.unavailable_reason())
    return True, f"Ready. Authorising will store a token for the account that approves it."


# ---------------------------------------------------------------------------------------------
# starting a flow
# ---------------------------------------------------------------------------------------------

def begin(platform: str, *, org_id: int, user_id: int) -> str:
    """Issue a `state`, store it, and return the URL to send the operator to.

    The state row carries the organisation and the person, so the callback can refuse a code
    that came back for a different organisation than the one that asked. That is the check that
    makes the CSRF defence organisation-aware rather than merely nonce-shaped.
    """
    ok, why = configured(platform)
    if not ok:
        raise OAuthError(why)
    spec = PROVIDERS[platform]

    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64) if spec["pkce"] else ""
    q("""INSERT INTO social_oauth_states (state, org_id, platform, started_by, code_verifier,
                                          expires_at)
         VALUES (%s,%s,%s,%s,%s, now() + make_interval(mins => %s))""",
      (state, org_id, platform, user_id, verifier, STATE_TTL_MINUTES))

    params = {
        "response_type": "code",
        spec.get("client_param", "client_id"): connectors._env(spec["client_id_env"]),
        "redirect_uri": redirect_uri(platform),
        "scope": spec.get("scope_sep", " ").join(spec["scopes"]),
        "state": state,
    }
    if spec["pkce"]:
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        params["code_challenge"] = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        params["code_challenge_method"] = "S256"
    if platform == "reddit":
        # Reddit issues a refresh token only when asked for permanent access. Without this the
        # flow succeeds and the integration stops working in an hour, which is the worst
        # combination.
        params["duration"] = "permanent"
    params.update(spec.get("extra") or {})

    return f"{spec['authorize']}?{urllib.parse.urlencode(params)}"


# ---------------------------------------------------------------------------------------------
# completing a flow
# ---------------------------------------------------------------------------------------------

def claim_state(state: str, *, org_id: int) -> dict:
    """Consume a state exactly once, or raise.

    Single use is enforced by the UPDATE's own WHERE clause rather than by reading then writing:
    two concurrent callbacks with the same state would both pass a read-then-check, and exactly
    one can pass `used_at IS NULL` in an UPDATE ... RETURNING.
    """
    if not state:
        raise OAuthError(
            "The platform did not return a state value, so this callback cannot be trusted and "
            "was refused. Start the connection again from the accounts page.")
    row = one("""UPDATE social_oauth_states SET used_at = now()
                  WHERE state = %s AND used_at IS NULL AND expires_at > now()
              RETURNING *""", (state,))
    if row is None:
        raise OAuthError(
            "This authorisation is not one this application is waiting for: it was already "
            "used, it expired, or it was not issued here. Nothing was connected. Start again "
            "from the accounts page.")
    if row["org_id"] != org_id:
        # The state was ours but belongs to another organisation's flow. Refuse rather than
        # attach: this is the exact confusion the organisation check exists to catch.
        raise OAuthError(
            "That authorisation was begun by a different organisation, so it was refused.")
    return row


def complete(platform: str, *, code: str, state: str, org_id: int, user_id: int) -> dict:
    """Exchange the code, read the account's identity, and store the token encrypted.

    Returns the `social_accounts` row. The refresh token is encrypted before it reaches the
    database and there is no code path that stores it otherwise -- with no key, `claim_state`
    has already failed through `configured`, so the flow cannot have been started.
    """
    claimed = claim_state(state, org_id=org_id)
    if claimed["platform"] != platform:
        raise OAuthError(
            f"This authorisation was begun for {claimed['platform']} and came back for "
            f"{platform}, so it was refused.")
    if not code:
        raise OAuthError(
            f"{platform} returned no authorisation code, which usually means the operator "
            f"declined. Nothing was connected.")

    spec = PROVIDERS[platform]
    tokens = _exchange(spec, code=code, verifier=claimed["code_verifier"])
    refresh = tokens.get("refresh_token")
    access = tokens.get("access_token")
    if not access:
        raise OAuthError(f"{platform} did not return an access token.")
    if not refresh:
        raise OAuthError(
            f"{platform} returned an access token but no refresh token, so this connection "
            f"would stop working within the hour. "
            + ("Reddit needs duration=permanent, which this flow requests -- check the app is "
               "registered as a 'web app'." if platform == "reddit" else
               "Remove this app's access at myaccount.google.com/permissions and connect again "
               "so Google issues a fresh refresh token." if platform == "youtube" else
               "Check the app has the scopes this flow asks for." if platform in (
                   "tiktok", "pinterest") else
               "X needs the offline.access scope, which this flow requests -- check the app's "
               "allowed scopes."))

    external_id, display_name = _identity(spec, access)
    scopes = (tokens.get("scope") or "").replace(",", " ").split()

    row = one("""INSERT INTO social_accounts
                   (org_id, platform, external_id, display_name, status, token_ciphertext,
                    scopes, connected_by, connection_mode)
                 VALUES (%s,%s,%s,%s,'connected',%s,%s,%s,'oauth')
                 ON CONFLICT (org_id, platform, external_id) DO UPDATE
                   SET display_name     = EXCLUDED.display_name,
                       status           = 'connected',
                       token_ciphertext = EXCLUDED.token_ciphertext,
                       scopes           = EXCLUDED.scopes,
                       last_error       = NULL,
                       connection_mode  = 'oauth',
                       updated_at       = now()
                 RETURNING *""",
              (org_id, platform, external_id, display_name, crypto.encrypt(refresh),
               scopes or list(spec["scopes"]), user_id))
    log.info("oauth connected platform=%s org=%s account=%s", platform, org_id, row["id"])
    return row


def _exchange(spec: dict, *, code: str, verifier: str) -> dict:
    """Swap an authorisation code for tokens.

    Both platforms want HTTP Basic with the client id and secret, which is also why the secret
    never appears in a URL.
    """
    platform = next(k for k, v in PROVIDERS.items() if v is spec)
    fields = {"grant_type": "authorization_code", "code": code,
              "redirect_uri": redirect_uri(platform)}
    if spec["pkce"]:
        fields["code_verifier"] = verifier
    extra, auth_headers = _client_fields(spec)
    fields.update(extra)
    try:
        return _unwrap(connectors._json_request(
            spec["token"], method="POST",
            data=urllib.parse.urlencode(fields).encode(), platform="OAuth",
            timeout=connectors._timeout("SOCIAL_OAUTH_TIMEOUT_SECONDS", 30),
            headers={"Content-Type": "application/x-www-form-urlencoded", **auth_headers}))
    except connectors.ConnectorError as exc:
        raise OAuthError(f"The authorisation code could not be exchanged. {exc}") from None


def _unwrap(parsed: dict) -> dict:
    """TikTok reports a token error as HTTP 200 with an `error` field; make that an error."""
    if isinstance(parsed, dict) and parsed.get("error") and not parsed.get("access_token"):
        raise connectors.ConnectorError(
            f"{parsed.get('error')}: {parsed.get('error_description') or ''}".strip())
    return parsed


def _identity(spec: dict, access: str) -> tuple[str, str]:
    """Who this token belongs to, as the platform reports it.

    Asked rather than assumed, because the whole point of a per-account token is knowing which
    account it is. A flow that stored a token against an operator-typed handle would attach the
    credential to the wrong row the first time somebody mistyped.
    """
    try:
        parsed = connectors._json_request(
            spec["identity"], platform="OAuth",
            timeout=connectors._timeout("SOCIAL_OAUTH_TIMEOUT_SECONDS", 30),
            headers={"Authorization": f"Bearer {access}"})
    except connectors.ConnectorError as exc:
        raise OAuthError(
            f"The token was issued but the account it belongs to could not be read, so nothing "
            f"was stored. {exc}") from None

    # X nests under `data`; Reddit returns the user object directly; YouTube returns a list of
    # the channels the token can manage, of which the first is the one consented for.
    if isinstance(parsed.get("items"), list):
        if not parsed["items"]:
            raise OAuthError("This Google account has no YouTube channel, so nothing was "
                             "stored. Create the channel first, then connect again.")
        channel = parsed["items"][0]
        title = str((channel.get("snippet") or {}).get("title") or "")
        return str(channel.get("id") or ""), (title or str(channel.get("id") or ""))[:200]
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else parsed
    if isinstance(data.get("user"), dict):          # TikTok: {"data": {"user": {...}}}
        data = data["user"]
    external_id = str(data.get("id") or data.get("open_id") or data.get("username")
                      or data.get("name") or "")
    handle = str(data.get("username") or data.get("display_name") or data.get("name") or "")
    if not external_id:
        raise OAuthError(
            "The platform did not report an account id for this token, so nothing was stored.")
    return external_id, (handle or external_id)[:200]


# ---------------------------------------------------------------------------------------------
# using and refreshing a stored token
# ---------------------------------------------------------------------------------------------

def access_token(account: dict) -> str:
    """A usable access token for this account, refreshing and re-storing as needed.

    THE ROTATION THAT USED TO BE A WARNING IS NOW STORED.

    X issues a new refresh token on every use with `offline.access`. `connectors._x_token` could
    only log that, because a process cannot write to its own environment -- so a deployment
    worked until the token rotated and then failed. Here the rotated value is encrypted and
    written back in the same call, which is the whole reason per-account storage matters.
    """
    spec = PROVIDERS.get(account["platform"])
    if spec is None:
        raise OAuthError(f"{account['platform']} does not use OAuth in this application.")
    if not account.get("token_ciphertext"):
        raise OAuthError(
            f"No stored token for {account['display_name'] or account['external_id']}. "
            f"Reconnect the account.")

    try:
        refresh = crypto.decrypt(account["token_ciphertext"])
    except crypto.CryptoUnavailable as exc:
        raise OAuthError(f"The stored token could not be read: {exc}") from None

    extra, auth_headers = _client_fields(spec)
    try:
        parsed = _unwrap(connectors._json_request(
            spec["token"], method="POST",
            data=urllib.parse.urlencode({"grant_type": "refresh_token",
                                         "refresh_token": refresh, **extra}).encode(),
            platform="OAuth",
            timeout=connectors._timeout("SOCIAL_OAUTH_TIMEOUT_SECONDS", 30),
            headers={"Content-Type": "application/x-www-form-urlencoded", **auth_headers}))
    except connectors.ConnectorError as exc:
        q("""UPDATE social_accounts SET status = 'needs_reauth', last_error = %s,
                                        updated_at = now()
              WHERE id = %s""", (str(exc)[:1000], account["id"]))
        raise OAuthError(
            f"The stored token was rejected, so this account is marked as needing "
            f"reconnection. {exc}") from None

    access = parsed.get("access_token")
    if not access:
        raise OAuthError("The platform returned no access token for this refresh.")

    rotated = parsed.get("refresh_token")
    if rotated and rotated != refresh:
        q("""UPDATE social_accounts SET token_ciphertext = %s, updated_at = now()
              WHERE id = %s""", (crypto.encrypt(rotated), account["id"]))
        log.info("rotated refresh token stored platform=%s account=%s",
                 account["platform"], account["id"])
    return str(access)


def token_for(org_id: int, platform: str) -> str | None:
    """An access token from a stored per-account credential, or None when there is none.

    None rather than raising, so a caller can fall back to the deployment-wide environment
    credential. That fallback is what keeps an existing deployment working after this lands:
    `connectors._x_token` and `social.reddit._token` try the stored token first and only then the
    environment variable.
    """
    account = one("""SELECT * FROM social_accounts
                      WHERE org_id = %s AND platform = %s AND status = 'connected'
                        AND token_ciphertext IS NOT NULL
                   ORDER BY updated_at DESC LIMIT 1""", (org_id, platform))
    if account is None:
        return None
    try:
        return access_token(account)
    except OAuthError as exc:
        log.warning("stored %s token unusable for org %s: %s", platform, org_id, exc)
        return None


def prune() -> int:
    """Delete spent and expired states. Returns how many went.

    Called after a successful callback rather than on a schedule, because that is the moment a
    row is known to be finished with and the table is tiny. An hour of grace past expiry is kept
    deliberately: a replay inside that window gets "this was already used" from `claim_state`
    instead of "not found", and the first is a clear answer where the second is a mystery.
    """
    gone = q("""DELETE FROM social_oauth_states
                 WHERE used_at < now() - interval '1 hour'
                    OR expires_at < now() - interval '1 hour'
             RETURNING state""")
    return len(gone)


def disconnect(account_id: int, org_id: int) -> bool:
    """Forget a stored token and mark the account disconnected.

    The ciphertext is nulled rather than kept "just in case". A credential nobody intends to use
    is a credential with only downside, and `revoked` is a state the publish path already
    refuses on.
    """
    row = one("""UPDATE social_accounts
                    SET token_ciphertext = NULL, status = 'disconnected', scopes = '{}',
                        updated_at = now()
                  WHERE id = %s AND org_id = %s RETURNING id""", (account_id, org_id))
    return row is not None
