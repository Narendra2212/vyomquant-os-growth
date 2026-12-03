"""Authenticated encryption for stored platform credentials, with a stated key-management story.

WHY THIS MODULE EXISTS NOW AND NOT EARLIER.

`social_accounts.token_ciphertext` has been documented since 015 as "Fernet ciphertext over the
refresh token", and `connectors.py` says plainly why it was never written to: inventing a
key-management story as a side effect of adding connectors means getting rotation, key location
and the fate of existing ciphertext subtly wrong, and a credential store that is weak while
appearing not to be is worse than one that is honestly absent. So credentials went into
environment variables instead.

That holds for one bot token. It stops holding for several, which is what multi-destination
publishing needs:

  * A Discord incoming webhook URL *is* the credential, and there is one per channel. Part 18 is
    explicit that several must not be collapsed into one global environment variable.
  * Telegram bot tokens become per-organisation rather than one global bot.
  * An OAuth refresh token for X or Reddit is per-account and arrives at runtime from a callback,
    so it cannot be an environment variable at all.

Hence this module, which is the key-management story written down rather than assumed.

THE STORY, IN FULL.

**The key lives in the environment, and nowhere else.** `SOCIAL_SECRET_KEY` holds a urlsafe
base64 32-byte Fernet key. In production it comes from AWS SSM Parameter Store as a SecureString
and is injected as an environment variable, which is how every other credential in this
application is already delivered. It is never written to the database, never logged (it is
declared in `safe.FIRST_PARTY_SECRET_ENVS`), and never defaulted -- there is no fallback key,
because a fallback key is a key an attacker also has.

**Absence is reported, never worked around.** With no key configured, `available()` is false and
`encrypt()` raises. Nothing falls back to storing plaintext, and no caller may treat a failure
here as a reason to store the secret some other way. This is the same posture
`storage.s3_available()` and `veo.sdk_available()` already take: a missing dependency becomes a
sentence on a page, not a silent downgrade.

**Rotation is a two-key window.** `SOCIAL_SECRET_KEY` encrypts; `SOCIAL_SECRET_KEY_PREVIOUS`, when
set, also decrypts. Rotating therefore means: move the current key to `SOCIAL_SECRET_KEY_PREVIOUS`,
put a new key in `SOCIAL_SECRET_KEY`, restart, then re-encrypt stored rows at leisure with
`rotate_row()` and drop the previous key. Nothing has to be re-encrypted before the restart,
which is what makes the rotation safe to perform under pressure. `MultiFernet` tries keys in
order, so decryption cost is one attempt in the common case.

**Ciphertext says which scheme produced it.** Every value is stored as `v1:<fernet token>`. The
prefix costs three bytes and buys the ability to change scheme later without guessing at the
format of what is already in the column -- a migration that has to infer whether a blob is
Fernet or something else is a migration that corrupts the ambiguous rows.

WHAT FERNET GIVES, AND THE ONE THING IT DOES NOT.

Fernet is AES-128-CBC with an HMAC-SHA256 authentication tag, so a tampered ciphertext fails to
decrypt rather than decrypting to something else. That is the property that matters for a
credential: a webhook URL an attacker can flip bits in is a webhook URL an attacker can redirect.

What it does not give is protection from someone who holds both the database and the environment.
This module raises the cost of a database-only compromise -- a stolen dump, a backup on the wrong
bucket -- and that is the threat it is built for. It is not a defence against a compromised
application host, and no amount of key ceremony inside this process would make it one.
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger(__name__)

#: Scheme marker on every stored value. See the docstring: three bytes, so a later scheme change
#: does not have to guess at the format of existing rows.
PREFIX = "v1:"

#: Name of the variable holding the active key, and the one holding the key being rotated out.
#: Named constants because they appear in operator-facing refusals, in `safe` and in
#: `.env.example`, and a typo across those is a credential that silently stops decrypting.
KEY_ENV = "SOCIAL_SECRET_KEY"
PREVIOUS_KEY_ENV = "SOCIAL_SECRET_KEY_PREVIOUS"


class CryptoUnavailable(RuntimeError):
    """No usable key, or no `cryptography` package.

    The message is operator-facing and names the variable to set. It never contains a key, a
    key fragment, or a plaintext -- this exception is raised on paths that are handling a
    credential, so its message is the one place a credential must not end up.
    """


def _fernet():
    """The `MultiFernet` for the configured keys, or raise `CryptoUnavailable`.

    Built per call rather than cached at import. Two reasons, both real: a deployment may rotate
    a key without restarting, and caching at import would make the import itself fail on a host
    that has no key -- which is every test host that is not testing encryption, and the API image
    before the key is provisioned.
    """
    try:
        from cryptography.fernet import Fernet, MultiFernet
    except ImportError:
        raise CryptoUnavailable(
            "The `cryptography` package is not installed on this host, so stored platform "
            "credentials cannot be encrypted or read. It is declared in "
            "growth_api/requirements.txt; rebuild the image. Nothing is stored unencrypted in "
            "the meantime.") from None

    raw_keys = [os.getenv(KEY_ENV, "").strip(), os.getenv(PREVIOUS_KEY_ENV, "").strip()]
    keys = []
    for index, raw in enumerate(raw_keys):
        if not raw:
            continue
        try:
            keys.append(Fernet(raw.encode()))
        except (ValueError, TypeError):
            # Name the variable, never the value. A malformed key in a log line is still a key.
            name = KEY_ENV if index == 0 else PREVIOUS_KEY_ENV
            raise CryptoUnavailable(
                f"{name} is set but is not a valid Fernet key. It must be 32 url-safe "
                f"base64-encoded bytes; generate one with "
                f"`python -c \"from cryptography.fernet import Fernet; "
                f"print(Fernet.generate_key().decode())\"`.") from None
    if not keys:
        raise CryptoUnavailable(
            f"{KEY_ENV} is not set, so platform credentials cannot be stored. Generate a key "
            f"with `python -c \"from cryptography.fernet import Fernet; "
            f"print(Fernet.generate_key().decode())\"`, put it in AWS SSM Parameter Store as a "
            f"SecureString, and inject it as {KEY_ENV}. Credentials are never stored "
            f"unencrypted, so connecting an account is refused until this is in place.")
    return MultiFernet(keys)


def available() -> bool:
    """Whether a credential can be encrypted on this host right now.

    Shaped like `storage.s3_available()` so a page can render the gap rather than raising. Callers
    that are about to store a secret should use this to refuse early with a good message; callers
    that are already committed should let `encrypt` raise.
    """
    try:
        _fernet()
    except CryptoUnavailable:
        return False
    return True


def unavailable_reason() -> str:
    """Why encryption is unavailable, or an empty string when it is available.

    Separate from `available()` so the dashboard can show the reason without a second code path
    deciding how to phrase it.
    """
    try:
        _fernet()
    except CryptoUnavailable as exc:
        return str(exc)
    return ""


def encrypt(plaintext: str) -> str:
    """Encrypt a credential for storage. Returns `v1:<token>`.

    Raises `CryptoUnavailable` rather than returning the input when there is no key. That
    distinction is the whole point of the module: a function that could return its argument
    unchanged is a function whose output cannot be assumed to be ciphertext, and a column holding
    a mixture is a column nobody can safely decrypt.
    """
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("Refusing to encrypt an empty credential.")
    token = _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")
    return PREFIX + token


def decrypt(stored: str) -> str:
    """Read a credential back. Raises `CryptoUnavailable` when it cannot be read.

    An unreadable value is an error rather than an empty string, because the caller is about to
    authenticate with whatever comes back: returning "" would turn a key problem into a confusing
    401 from the platform, three layers away from the cause.
    """
    if not stored:
        raise CryptoUnavailable("No credential is stored for this destination.")
    if not stored.startswith(PREFIX):
        raise CryptoUnavailable(
            "The stored credential is not in the expected format, so it cannot be read. It may "
            "predate encrypted storage. Reconnect the destination to store it again.")
    from cryptography.fernet import InvalidToken
    try:
        return _fernet().decrypt(stored[len(PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken:
        raise CryptoUnavailable(
            f"The stored credential cannot be decrypted with the current key. If {KEY_ENV} was "
            f"rotated, set the old key as {PREVIOUS_KEY_ENV} so existing rows stay readable, or "
            f"reconnect the destination to store the credential again.") from None


def rotate(stored: str) -> str:
    """Re-encrypt an existing value under the current primary key.

    The second half of the rotation procedure in the module docstring: after a restart with the
    new key primary and the old one previous, this moves a row onto the new key so the old one can
    be dropped. `MultiFernet.rotate` does exactly this and is used rather than
    decrypt-then-encrypt so the plaintext never becomes a local variable here.
    """
    if not stored or not stored.startswith(PREFIX):
        raise CryptoUnavailable("Nothing to rotate: the stored value is not in `v1:` format.")
    from cryptography.fernet import InvalidToken
    try:
        rotated = _fernet().rotate(stored[len(PREFIX):].encode("ascii"))
    except InvalidToken:
        raise CryptoUnavailable(
            "This credential cannot be decrypted with any configured key, so it cannot be "
            "rotated. Reconnect the destination.") from None
    return PREFIX + rotated.decode("ascii")


def fingerprint(stored: str) -> str:
    """A short, non-reversible label for a stored credential, for the UI.

    Part 6.1 forbids showing a complete webhook URL after configuration, and an operator still
    needs to tell two stored webhooks apart. This is eight hex characters of a SHA-256 over the
    *ciphertext*, which identifies the row without touching the plaintext and without needing a
    key to compute -- so the accounts page renders it even on a host with no key configured.
    """
    import hashlib
    if not stored:
        return ""
    return hashlib.sha256(stored.encode("utf-8")).hexdigest()[:8]
