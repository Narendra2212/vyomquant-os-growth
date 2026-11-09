"""Token_Manager: the Creator_Token lifecycle (R16.1, R16.3, R16.4, R16.5).

`creator_tokens` is the authority and `affiliates.token` is a mirror of the current active
token, because `invite_affiliate`, `/contract/{token}` and the payout statement email all
build links from it.

`uq_creator_tokens_active` -- a partial unique index on `(affiliate_id) WHERE revoked_at IS
NULL` -- is what enforces "exactly one active token". Rotation therefore issues the new
token and revokes the old one inside a single `db.conn()` block: were the revoke dropped by
a failed branch or lost to a concurrent rotation, the commit fails against that index rather
than leaving two working tokens, one of which nobody knows about.

No fixed-calendar expiry (R16.5): a creator keeps access to their earnings statements for as
long as they hold a programme relationship, and revocation is driven by affiliate status
instead (task 10.2).
"""
import secrets

from .db import conn, one


#: 192 bits of entropy. 24 random bytes rendered base64url, which is exactly what the
#: pre-feature `invite_affiliate` minted, so an adopted token and a new one are the same
#: shape and no link already emailed becomes unrecognisable.
TOKEN_BYTES = 24


def _mint() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


def resolve(token: str) -> dict | None:
    """The affiliate a live token belongs to, or None (R16.1).

    Reads `creator_tokens` rather than the mirror, and requires `revoked_at IS NULL`, so a
    revoked token stops working the moment it is revoked rather than whenever the mirror is
    next written.
    """
    if not token:
        return None
    return one("SELECT a.* FROM affiliates a JOIN creator_tokens t"
               " ON t.affiliate_id = a.id WHERE t.token = %s AND t.revoked_at IS NULL",
               (token,))


def active(affiliate_id: int) -> str | None:
    """The affiliate's current live token, or None."""
    row = one("SELECT token FROM creator_tokens WHERE affiliate_id=%s"
              " AND revoked_at IS NULL", (affiliate_id,))
    return row["token"] if row else None


def issue(affiliate_id: int, *, actor_id=None) -> str:
    """Issue a token for an affiliate that has none; return the live one if it already has.

    Idempotent deliberately. `invite_affiliate` can run twice for one approval, and minting
    a second token there would either fail `uq_creator_tokens_active` or orphan the link
    that was already emailed.
    """
    with conn() as c:
        row = c.execute("SELECT token FROM creator_tokens WHERE affiliate_id=%s"
                        " AND revoked_at IS NULL", (affiliate_id,)).fetchone()
        if row:
            return row["token"]
        token = _mint()
        c.execute("INSERT INTO creator_tokens (affiliate_id, token, issued_by)"
                  " VALUES (%s,%s,%s)", (affiliate_id, token, actor_id))
        c.execute("UPDATE affiliates SET token=%s WHERE id=%s", (token, affiliate_id))
    return token


def rotate(affiliate_id: int, *, actor_id=None, reason="rotated") -> str:
    """Issue a new token and revoke the previous one in ONE transaction (R16.4).

    The single `conn()` block is the point. Two `q()` calls would leave a window in which
    either zero or two tokens are active, and the index would only catch the second of
    those -- at a moment when the new link had already been queued to the creator.
    """
    token = _mint()
    with conn() as c:
        c.execute("UPDATE creator_tokens SET revoked_at=now(), revoked_by=%s,"
                  " revoke_reason=%s WHERE affiliate_id=%s AND revoked_at IS NULL",
                  (actor_id, reason, affiliate_id))
        c.execute("INSERT INTO creator_tokens (affiliate_id, token, issued_by)"
                  " VALUES (%s,%s,%s)", (affiliate_id, token, actor_id))
        c.execute("UPDATE affiliates SET token=%s WHERE id=%s", (token, affiliate_id))
    _queue_link(affiliate_id, token)
    return token


def revoke_all(affiliate_id: int, *, actor_id=None, reason="revoked") -> int:
    """Revoke every live token and clear the mirror (R16.3, R16.6).

    Clearing `affiliates.token` is what makes `/contract/{token}` 404 as well as the portal:
    both resolve through the mirror, so a stale mirror would keep a terminated creator's
    contract link working.
    """
    with conn() as c:
        rows = c.execute("UPDATE creator_tokens SET revoked_at=now(), revoked_by=%s,"
                         " revoke_reason=%s WHERE affiliate_id=%s AND revoked_at IS NULL"
                         " RETURNING id", (actor_id, reason, affiliate_id)).fetchall()
        c.execute("UPDATE affiliates SET token=NULL WHERE id=%s", (affiliate_id,))
    return len(rows)


def _queue_link(affiliate_id: int, token: str) -> None:
    """Queue the new portal link through `save_draft` (R16.4).

    Queued, never sent. `save_draft` is the compliance gate every outbound message passes,
    and `/send/approved` is deliberately switched off, so queuing is the complete behaviour.
    Imported inside the function because `affiliates` reaches this module and a module-level
    import would close the cycle.
    """
    from .affiliates import PUBLIC_URL
    from .common import save_draft
    aff = one("SELECT name, email, contact_id FROM affiliates WHERE id=%s", (affiliate_id,))
    if not aff or not aff["email"]:
        return
    first = (aff["name"] or "there").split()[0]
    save_draft("affiliate", "email", "Your new VyomQuant creator dashboard link",
               "Hi " + first + ",\n\nYour creator dashboard link has been renewed, and the"
               " previous one no longer works.\n\n" + PUBLIC_URL + "/p/" + token
               + "\n\nNarendra", contact_id=aff["contact_id"])

