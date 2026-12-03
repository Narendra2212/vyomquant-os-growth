"""Multi-destination social publishing: the destination model and the provider registry.

WHERE THIS SITS, AND WHAT IT DELIBERATELY DOES NOT TOUCH.

`publishing.py` is the approval gate and stays exactly as it is. Its docstring says "the gate is
the product", and nothing in this package weakens it: a provider here is only ever reached from
`publishing.publish_target`, which has already refused anything whose status is not `approved` or
`scheduled`, has already run the compliance check twice, and has already claimed the target row
as a duplicate guard. This package cannot publish anything. It can only carry out a publication
the gate already authorised.

`connectors.py` stays too. It drives Telegram, Reddit and X from environment credentials against
one account per platform, and every target created before 023 depends on that behaviour. This
package is the layer above it, not a replacement: where a target names a destination, the
provider here handles it; where a target does not, `connectors` resolves the platform's single
connected account exactly as before.

THE DISTINCTION THIS PACKAGE ADDS: ACCOUNT VERSUS DESTINATION.

A `social_accounts` row is a credential and an identity -- this bot, this authorised user, this
app registration. A `social_destinations` row is a *place* -- this channel, this group, this
subreddit, this webhook. The split is not bookkeeping. Permission is a property of the place: one
Discord bot token is an administrator of one channel and a muted member of the next, and one
Reddit account is welcome in one subreddit and banned from another. A model with only accounts has
to answer "can this publish" with a guess.

THE PROVIDER CONTRACT.

A provider module registers a `Provider` describing what it can do and how. Four callables, all
optional except `publish`:

    publish(target, destination) -> dict      carry out one authorised publication
    verify(destination)          -> Verdict   can this credential post *here*, right now
    readiness()                  -> Readiness is this platform configured at all
    mode()                       -> str       which integration route is actually live

`mode()` exists because of Reddit. Part 4.1 requires a provider to report which integration mode
is genuinely active rather than implying a capability it does not have, and a string the UI prints
is harder to get wrong than a comment nobody reads.

WHAT A PUBLISH RETURNS.

The same contract `publishing._dispatch_publish` already expects:

    {"external_post_id": str, "external_url": str, "draft_kind": str, "error": str}

`external_post_id` is the one that matters. `publish_target` marks a target `published` only when
it is present and `failed` otherwise, which is requirement 4.9's rule that only the platform's own
confirmation counts. A provider that cannot confirm returns no id and an `error` saying why. It
must never invent one.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Callable

from .. import crypto
from ..db import one, q

log = logging.getLogger(__name__)

#: Destination statuses from which a publish may be attempted. `unverified` is excluded on
#: purpose: a destination nobody has checked is not a destination this application posts to.
PUBLISHABLE_STATUS: frozenset[str] = frozenset({"active"})


# ---------------------------------------------------------------------------------------------
# provider registry
# ---------------------------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class Readiness:
    """Whether a platform is configured, and what to do when it is not.

    `detail` names the variable or the setup step. "Not configured" on its own sends an operator
    to read source code, which is the failure this dataclass exists to prevent.
    """

    ok: bool
    detail: str
    #: The integration route that would actually be used. Printed by the dashboard beside the
    #: platform name, so a reader can tell an authorised API path from a manual fallback.
    mode: str = ""


@dataclass(frozen=True, slots=True)
class Verdict:
    """The result of checking one destination against the live platform.

    `status` is written straight to `social_destinations.status`, so the vocabulary is the
    column's CHECK: active, unverified, needs_permission, disabled, revoked.
    """

    status: str
    detail: str
    permissions: tuple[str, ...] = ()
    #: Anything worth keeping from the platform's reply -- a guild name, a chat type, a
    #: subreddit's submission rules. Merged into `social_destinations.metadata`.
    metadata: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Provider:
    """One platform's integration."""

    key: str
    label: str
    publish: Callable[[dict, dict | None], dict]
    verify: Callable[[dict], Verdict] | None = None
    readiness: Callable[[], Readiness] | None = None
    #: Connection modes this provider supports, for the connect form.
    modes: tuple[str, ...] = ("api",)
    #: Whether one account on this platform can hold several destinations. False for X, where an
    #: account publishes as itself and there is nowhere else for a post to go.
    many_destinations: bool = True


#: platform key -> Provider. Populated by `register()` at startup, so a platform's absence is
#: read from the absence of a key rather than hard-coded in the UI.
PROVIDERS: dict[str, Provider] = {}


def register() -> list[str]:
    """Register every provider in this package. Idempotent.

    Called from `main.py` alongside `connectors.register()`. Idempotent because the test suite
    imports `main` many times and a registry that doubled its entries would make a second import
    change behaviour.

    Two registries are written, and the difference matters. `PROVIDERS` always gets every
    provider, because the dashboard needs to describe a platform that is switched off -- that is
    what renders "Discord is available but DISCORD_ENABLED is false" instead of silence.
    `publishing.CONNECTORS` gets only the ones that are actually enabled, which is the rule
    `connectors.register()` already follows: `publishing._dispatch_publish` renders a missing key
    as "no connector is configured" with the platform's own setup note, and that is a better
    message for an unconfigured platform than a refusal from inside the provider.
    """
    from .. import publishing
    from . import discord

    for provider in (discord.PROVIDER,):
        PROVIDERS[provider.key] = provider
        ready = provider.readiness() if provider.readiness else Readiness(ok=True, detail="")
        if ready.ok:
            publishing.CONNECTORS[provider.key] = provider.publish
        else:
            publishing.CONNECTORS.pop(provider.key, None)
    return sorted(k for k in PROVIDERS if k in publishing.CONNECTORS)


def provider_for(platform: str) -> Provider | None:
    return PROVIDERS.get(platform)


def readiness(platform: str) -> Readiness:
    """Whether this platform may be published to, and why not when it may not.

    Falls back to `connectors.readiness` for the three platforms that module owns, so the
    dashboard has one function to call for every platform regardless of which layer implements
    it.
    """
    provider = PROVIDERS.get(platform)
    if provider is not None and provider.readiness is not None:
        return provider.readiness()
    from .. import connectors
    if platform in connectors.SUPPORTED:
        ok, detail = connectors.readiness(platform)
        return Readiness(ok=ok, detail=detail, mode="api" if ok else "")
    return Readiness(
        ok=False,
        mode="",
        detail=(f"No {platform} provider exists in this application. Approved content for it "
                f"waits rather than being lost."))


# ---------------------------------------------------------------------------------------------
# destinations
# ---------------------------------------------------------------------------------------------

def create_destination(*, org_id: int, account_id: int, platform: str,
                       external_destination_id: str, destination_name: str = "",
                       destination_type: str = "channel", connection_mode: str = "api",
                       secret: str | None = None, created_by: int | None = None,
                       metadata: dict | None = None) -> dict:
    """Record a place an account can publish to.

    `org_id` is the caller's authenticated organisation and is never taken from a request field --
    `orgs.require_org()` is the only acceptable source, which is the rule `orgs.py` states and the
    reason this parameter is keyword-only and documented rather than inferred.

    The account is re-read under the same `org_id` before anything is written. That is not
    belt-and-braces: an account id is a small integer that appears in a form, and a destination
    attached to another organisation's account would publish that organisation's credential to
    this organisation's channel.

    `secret` is a per-destination credential -- a Discord incoming webhook URL is the whole
    example. It is encrypted through `crypto.encrypt` before it reaches the database and there is
    no code path that stores it otherwise: when no key is configured, this function raises and the
    destination is not created. Refusing to create the destination is the correct outcome, because
    the alternative is a plaintext credential in a column.

    The row is created `unverified`. Nothing publishes to it until `verify_destination` has asked
    the platform whether this credential may post here, and -- for a promotional post to a
    community -- until a named person has confirmed it is permitted.
    """
    account = one("SELECT * FROM social_accounts WHERE id = %s AND org_id = %s",
                  (account_id, org_id))
    if account is None:
        raise ValueError("That account does not belong to this organisation.")
    if account["platform"] != platform:
        raise ValueError(f"That account is a {account['platform']} account, not {platform}.")

    external_destination_id = (external_destination_id or "").strip()
    if not external_destination_id:
        raise ValueError("A destination needs an identifier: a channel id, a group id or a "
                         "community name.")

    ciphertext = None
    if secret:
        # Raises CryptoUnavailable when no key is configured. Deliberately not caught here: the
        # caller renders the message, and the row is not created.
        ciphertext = crypto.encrypt(secret)

    return one("""INSERT INTO social_destinations
                    (org_id, social_account_id, platform, external_destination_id,
                     destination_name, destination_type, connection_mode, secret_ciphertext,
                     status, metadata, created_by)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'unverified',%s,%s)
                  ON CONFLICT (org_id, platform, external_destination_id) DO UPDATE
                    SET destination_name = EXCLUDED.destination_name,
                        destination_type = EXCLUDED.destination_type,
                        connection_mode  = EXCLUDED.connection_mode,
                        social_account_id = EXCLUDED.social_account_id,
                        -- A reconnect without a new secret keeps the stored one rather than
                        -- nulling it: COALESCE on the *excluded* value, so supplying a new
                        -- secret replaces it and omitting one leaves it alone.
                        secret_ciphertext = COALESCE(EXCLUDED.secret_ciphertext,
                                                     social_destinations.secret_ciphertext),
                        -- Back to unverified on any reconnect. The place may be the same; the
                        -- permission is not known to be.
                        status = 'unverified',
                        metadata = EXCLUDED.metadata,
                        updated_at = now()
                  RETURNING *""",
               (org_id, account_id, platform, external_destination_id,
                (destination_name or external_destination_id)[:200], destination_type,
                connection_mode, ciphertext, json.dumps(metadata or {}), created_by))


def destination(destination_id: int, org_id: int) -> dict | None:
    """One destination, scoped to the organisation. None when it does not resolve.

    The `org_id` predicate is in the query rather than checked afterwards, which is the pattern
    `orgs.py` asks every new query to follow: a predicate that is part of the statement cannot be
    forgotten by a later edit to the branch that reads the result.
    """
    return one("SELECT * FROM social_destinations WHERE id = %s AND org_id = %s",
               (destination_id, org_id))


def list_destinations(org_id: int, *, platform: str = "", account_id: int | None = None,
                      status: str = "") -> list[dict]:
    """Destinations for this organisation, newest first, optionally filtered."""
    sql = ["SELECT d.*, a.display_name AS account_name, a.identity_key, a.status AS account_status",
           "FROM social_destinations d",
           "JOIN social_accounts a ON a.id = d.social_account_id",
           "WHERE d.org_id = %s"]
    params: list = [org_id]
    if platform:
        sql.append("AND d.platform = %s")
        params.append(platform)
    if account_id:
        sql.append("AND d.social_account_id = %s")
        params.append(account_id)
    if status:
        sql.append("AND d.status = %s")
        params.append(status)
    sql.append("ORDER BY d.platform, d.destination_name")
    return q(" ".join(sql), tuple(params))


def destination_secret(dest: dict) -> str:
    """The decrypted per-destination credential.

    Raises `crypto.CryptoUnavailable` when it cannot be read, rather than returning an empty
    string: the caller is about to authenticate with the result, and "" would turn a key problem
    into a confusing rejection from the platform three layers away from the cause.
    """
    return crypto.decrypt(dest.get("secret_ciphertext") or "")


def confirm_posting(destination_id: int, org_id: int, user, *, note: str = "") -> dict:
    """Record that a named person confirmed this account may post here.

    Part 4.3's requirement, and the reason it is a stored who-and-when rather than a boolean:
    "somebody ticked a box" is not an audit record. Joining a subreddit is not permission to
    promote in it, and this is the row that says a human checked.
    """
    row = one("""UPDATE social_destinations
                    SET posting_confirmed_at = now(), posting_confirmed_by = %s,
                        last_reviewed_at = now(),
                        guidelines = CASE WHEN %s <> '' THEN %s ELSE guidelines END,
                        updated_at = now()
                  WHERE id = %s AND org_id = %s
              RETURNING *""",
               (user["id"], note.strip(), note.strip()[:4000], destination_id, org_id))
    if row is None:
        raise ValueError("That destination does not belong to this organisation.")
    return row


def set_community_rules(destination_id: int, org_id: int, *, promotional_allowed: bool,
                        requires_moderator_approval: bool, min_hours_between_posts: int,
                        rules_url: str, guidelines: str,
                        allowed_content_types: list[str]) -> dict:
    """Store the community's own rules, as an operator recorded them.

    These gate publishing rather than decorate a page, which is why they are columns: a gate that
    reads an optional key out of a JSONB blob passes silently when the key is misspelled.
    """
    row = one("""UPDATE social_destinations
                    SET promotional_allowed = %s, requires_moderator_approval = %s,
                        min_hours_between_posts = %s, rules_url = %s, guidelines = %s,
                        allowed_content_types = %s, last_reviewed_at = now(), updated_at = now()
                  WHERE id = %s AND org_id = %s
              RETURNING *""",
               (bool(promotional_allowed), bool(requires_moderator_approval),
                max(0, int(min_hours_between_posts)), (rules_url or "")[:500],
                (guidelines or "")[:4000], allowed_content_types or [],
                destination_id, org_id))
    if row is None:
        raise ValueError("That destination does not belong to this organisation.")
    return row


def verify_destination(destination_id: int, org_id: int) -> Verdict:
    """Ask the platform whether this credential may post to this place, and store the answer.

    A verdict is written even when it is bad, because `needs_permission` with the platform's own
    explanation is the single most useful thing the accounts page can show: it is the difference
    between "Discord failed" and "the bot is not a member of this channel".
    """
    dest = destination(destination_id, org_id)
    if dest is None:
        raise ValueError("That destination does not belong to this organisation.")
    provider = PROVIDERS.get(dest["platform"])
    if provider is None or provider.verify is None:
        verdict = Verdict(
            status=dest["status"],
            detail=(f"This application cannot check a {dest['platform']} destination's "
                    f"permissions, so its status is left as recorded rather than being claimed "
                    f"as verified."))
        _record_verdict(dest, verdict)
        return verdict
    try:
        verdict = provider.verify(dest)
    except Exception as exc:
        verdict = Verdict(status="unverified",
                          detail=f"The check could not be completed: {type(exc).__name__}: {exc}")
    _record_verdict(dest, verdict)
    return verdict


def _record_verdict(dest: dict, verdict: Verdict) -> None:
    merged = dict(dest.get("metadata") or {})
    merged.update(verdict.metadata or {})
    q("""UPDATE social_destinations
            SET status = %s, permissions = %s, metadata = %s, last_reviewed_at = now(),
                updated_at = now()
          WHERE id = %s""",
      (verdict.status, list(verdict.permissions), json.dumps(merged), dest["id"]))
    q("""INSERT INTO social_account_health (org_id, account_id, health_status, detail)
         VALUES (%s,%s,%s,%s)""",
      (dest["org_id"], dest["social_account_id"], _health_of(verdict.status),
       verdict.detail[:1000]))


_HEALTH_BY_STATUS = {
    "active": "healthy",
    "unverified": "unconfigured",
    "needs_permission": "degraded",
    "revoked": "unauthorised",
    "disabled": "unconfigured",
}


def _health_of(status: str) -> str:
    return _HEALTH_BY_STATUS.get(status, "degraded")


# ---------------------------------------------------------------------------------------------
# the pre-publication gates this package owns
# ---------------------------------------------------------------------------------------------

def destination_block(dest: dict, *, promotional: bool = True) -> str:
    """Why this destination must not be published to right now, or an empty string.

    Separate from `publishing.validate_target`, which checks the *content* against the platform's
    limits. This checks the *place*: is it verified, has a human confirmed posting is permitted,
    is a promotional post allowed here, and has the frequency window elapsed.

    Returns a sentence rather than a boolean because every one of these is something an operator
    has to go and do, and a bare False tells them nothing about which.
    """
    if dest["status"] not in PUBLISHABLE_STATUS:
        return (f"{dest['destination_name']} is {dest['status'].replace('_', ' ')}. Verify the "
                f"destination before publishing to it.")
    if dest["posting_confirmed_at"] is None:
        return (f"Nobody has confirmed that this account is allowed to post in "
                f"{dest['destination_name']}. Membership of a community is not permission to "
                f"post in it, so this is confirmed by a person rather than assumed.")
    if promotional and not dest["promotional_allowed"]:
        return (f"{dest['destination_name']} is not marked as allowing promotional posts. Read "
                f"the community's rules and record the answer before publishing marketing "
                f"content there.")
    gap = int(dest.get("min_hours_between_posts") or 0)
    if gap and dest.get("last_posted_at"):
        row = one("""SELECT now() - %s >= make_interval(hours => %s) AS elapsed,
                            %s + make_interval(hours => %s) AS next_allowed""",
                  (dest["last_posted_at"], gap, dest["last_posted_at"], gap))
        if row is not None and not row["elapsed"]:
            return (f"{dest['destination_name']} accepts a post every {gap}h and the last one "
                    f"was at {dest['last_posted_at']:%Y-%m-%d %H:%M}. The next is allowed from "
                    f"{row['next_allowed']:%Y-%m-%d %H:%M}.")
    return ""


def duplicate_block(org_id: int, dest: dict, body: str) -> str:
    """Why this text must not go to this destination, or an empty string.

    Two different rules, both from Part 12, and they are separate because they fail for different
    reasons:

    **The same text already went here.** A re-post of identical content to one community is spam
    by every platform's definition and usually by the community's too.

    **The same text already went to another community on this platform.** Part 4.4 forbids mass
    cross-posting of substantially similar promotional content. This is the rule that stops one
    body being sprayed at six subreddits, and it is checked across destinations rather than within
    one.

    Similarity is exact-match on the normalised body rather than a fuzzy score. That is a
    deliberate floor, not an approximation of the real rule: a cheap exact check that never
    produces a false accusation is enforceable, and the genuine judgement about "substantially
    similar" belongs to the human reviewer the gate already requires. A similarity threshold here
    would block legitimate posts and give false confidence about the ones it let through.
    """
    normalised = " ".join((body or "").split()).lower()
    if not normalised:
        return ""
    same_place = one("""SELECT t.id, t.published_at FROM social_platform_targets t
                         WHERE t.org_id = %s AND t.destination_id = %s
                           AND t.status = 'published'
                           AND lower(regexp_replace(t.body, '\\s+', ' ', 'g')) = %s
                         ORDER BY t.published_at DESC LIMIT 1""",
                     (org_id, dest["id"], normalised))
    if same_place is not None:
        return (f"This exact text was already published to {dest['destination_name']}"
                + (f" on {same_place['published_at']:%Y-%m-%d}" if same_place["published_at"]
                   else "")
                + ". Re-posting identical content to one community is spam. Edit this "
                  "destination's copy.")
    elsewhere = one("""SELECT d.destination_name, t.published_at
                         FROM social_platform_targets t
                         JOIN social_destinations d ON d.id = t.destination_id
                        WHERE t.org_id = %s AND t.platform = %s AND d.id <> %s
                          AND t.status = 'published'
                          AND lower(regexp_replace(t.body, '\\s+', ' ', 'g')) = %s
                        ORDER BY t.published_at DESC LIMIT 1""",
                    (org_id, dest["platform"], dest["id"], normalised))
    if elsewhere is not None:
        return (f"This exact text was already published to "
                f"{elsewhere['destination_name']}. Posting substantially the same promotional "
                f"content to several communities is mass cross-posting, which every one of these "
                f"platforms treats as spam. Write copy that addresses "
                f"{dest['destination_name']} specifically.")
    return ""


# ---------------------------------------------------------------------------------------------
# recording what the platform returned
# ---------------------------------------------------------------------------------------------

def record_post(target: dict, *, sequence: int = 0, provider_post_id: str,
                published_url: str = "", provider_request_id: str = "",
                response_metadata: dict | None = None) -> dict | None:
    """Record one published post against a target. Returns None when already recorded.

    The unique index on `(target_id, sequence)` does the real work: this returns None rather than
    raising when the row already exists, which is what makes a resumed thread publish safe. A
    retry walks the same sequence numbers, the posts already sent come back None, and only the
    missing ones are actually sent. Part 5's "resume only missing posts, never duplicate during a
    retry" is then a property of the schema rather than of the caller's care.
    """
    return one("""INSERT INTO social_platform_post_data
                    (org_id, target_id, sequence, provider_request_id, provider_post_id,
                     published_url, response_metadata)
                  VALUES (%s,%s,%s,%s,%s,%s,%s)
                  ON CONFLICT (target_id, sequence) DO NOTHING
                  RETURNING *""",
               (target["org_id"], target["id"], sequence, provider_request_id[:200],
                provider_post_id[:200], published_url[:1000],
                json.dumps(_trim(response_metadata or {}))))


def posts_of(target_id: int) -> list[dict]:
    """Every post recorded for a target, in thread order."""
    return q("""SELECT * FROM social_platform_post_data WHERE target_id = %s
                 ORDER BY sequence""", (target_id,))


def mark_posted(destination_id: int | None) -> None:
    """Advance a destination's frequency clock. No-op for a target with no destination."""
    if not destination_id:
        return
    q("UPDATE social_destinations SET last_posted_at = now(), updated_at = now() WHERE id = %s",
      (destination_id,))


def _trim(payload: dict, limit: int = 4000) -> dict:
    """A provider response small enough to store.

    A platform can return a large object -- Reddit's submit reply embeds the whole listing -- and
    the useful part is the identifiers. Stored whole when small, replaced by a note when not, so
    the column never becomes the reason a publish fails.
    """
    try:
        encoded = json.dumps(payload)
    except (TypeError, ValueError):
        return {"note": "The provider response could not be serialised."}
    if len(encoded) <= limit:
        return payload
    return {"note": f"The provider response was {len(encoded)} bytes and has been omitted.",
            "keys": sorted(payload)[:40]}


def destination_of(target: dict) -> dict | None:
    """The destination a target publishes to, or None for a pre-023 target.

    None is the normal, supported answer rather than an error: every target created before 023
    carries a NULL `destination_id` and is published through `connectors`, which resolves the
    platform's single connected account. A provider that gets None must either handle the
    single-account case or refuse clearly.
    """
    if not target.get("destination_id"):
        return None
    return one("SELECT * FROM social_destinations WHERE id = %s AND org_id = %s",
               (target["destination_id"], target["org_id"]))
