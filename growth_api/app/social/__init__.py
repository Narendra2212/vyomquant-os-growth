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
import os
import secrets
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
class Metrics:
    """What one published post did, or why the platform will not say.

    `available` is the field that matters. Requirement 12.2 forbids an unavailable metric reading
    as a zero, so a provider that cannot collect returns `available=False` with a reason rather
    than an empty `values` dict that a caller would render as zeroes.

    `values` is each platform's own vocabulary, not a shared schema. Reddit's `score` is upvotes
    minus downvotes and can be negative; X's `impression_count` is a view count; a Discord
    reaction total is neither. Flattening them into one column named `likes` would produce a
    cross-platform sum that means nothing.
    """

    available: bool
    reason: str = ""
    values: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Provider:
    """One platform's integration."""

    key: str
    label: str
    publish: Callable[[dict, dict | None], dict]
    verify: Callable[[dict], Verdict] | None = None
    readiness: Callable[[], Readiness] | None = None
    #: Collect engagement for one published target. None means this platform has no metrics
    #: route at all, which is reported as unavailable rather than as zeroes.
    metrics: Callable[[dict, dict | None], Metrics] | None = None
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

    Registration order matters for X and is deliberate. `main.py` calls
    `connectors.register()` first, which puts `connectors.publish_x` in `CONNECTORS`, and then
    this function replaces it with `social.x.publish`. The replacement is a superset: it handles a
    single post as a one-part thread, it is destination-aware, and it refuses a target carrying
    media instead of publishing the text and dropping the image silently. That last difference is
    the reason the override is wanted rather than tolerated -- the old path would have published
    something the reviewer did not approve, minus its picture.

    Telegram is overridden for the same reason, with one addition: its `publish` hands a target
    that names no destination straight back to `connectors.publish_telegram`, so the
    pre-destination single-chat path keeps its exact behaviour rather than being reimplemented
    and risking a difference.

    Reddit is the case the two-registry split was built for. Its provider is always in
    `PROVIDERS`, so the dashboard can report that it is in manual mode and why; its `readiness`
    is false in that mode, so it stays out of `CONNECTORS` and no automated publish is possible.
    That is Part 4.2's "mark Reddit publishing as unavailable" enforced by the registry rather
    than by a comment.
    """
    from .. import publishing
    from . import (blog, bluesky, devto, discord, facebook, instagram, linkedin, manual, mastodon,
                   pinterest, postiz, reddit, telegram, threads, tiktok, x, youtube)

    # Every platform Postiz can reach is wrapped so a destination imported from Postiz -- or a
    # platform whose own API is not configured -- publishes through the relay, while a
    # configured native route keeps working exactly as before. See `social/postiz.py`.
    natives = (blog.PROVIDER, bluesky.PROVIDER, devto.PROVIDER, discord.PROVIDER, facebook.PROVIDER,
               instagram.PROVIDER, linkedin.PROVIDER, mastodon.PROVIDER, reddit.PROVIDER,
               telegram.PROVIDER, threads.PROVIDER, x.PROVIDER, youtube.PROVIDER,
               tiktok.PROVIDER, pinterest.PROVIDER)
    # Without a Postiz key nothing is wrapped: every native route is exactly what it was.
    relay = bool(postiz.api_key())
    routed = tuple(postiz.route(p) if relay and p.key in postiz.IDENTIFIERS else p
                   for p in natives)
    # Platforms reachable only through Postiz (Google Business, Medium, Lemmy, Slack, Skool...).
    extra = tuple(postiz.postiz_only_providers()) if relay else ()
    for provider in routed + extra + (manual.WHATSAPP, manual.TRADINGVIEW):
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
    if dest.get("connection_mode") == "manual":
        # Posted by hand: there is no credential, so there is nothing to check and nothing that
        # can expire. Checking it anyway marked every post-by-hand destination disabled, which
        # silently dropped those platforms from carousels and videos.
        verdict = Verdict(status="active",
                          detail="Posted by hand from the manual queue; there is no account "
                                 "login to check.")
        _record_verdict(dest, verdict)
        return verdict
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


#: Platforms where a destination is somebody else's community, so posting promotional content
#: there needs a recorded answer on whether promotion is permitted (Part 4.4).
#:
#: One definition rather than a `promotional=True` literal at each call site. It was a literal in
#: `reddit.publish` and absent from the composer, which previewed a weaker gate than the one that
#: would actually apply -- the destination showed "ready" and then refused at publish.
#:
#: Discord and Telegram destinations are the company's own channels. The meaningful gate there is
#: that a named person confirmed the destination, which `destination_block` checks regardless.
PROMOTIONAL_CLEARANCE_PLATFORMS: frozenset[str] = frozenset({"reddit", "lemmy"})


def needs_promotional_clearance(platform: str) -> bool:
    """Whether this platform's destinations require `promotional_allowed` before publishing."""
    return platform in PROMOTIONAL_CLEARANCE_PLATFORMS


#: Platforms whose destinations are the organisation's *own* channels rather than somebody else's
#: community. One announcement reaching several of them is ordinary publishing, not spam.
#:
#: The same distinction `PROMOTIONAL_CLEARANCE_PLATFORMS` draws, read from the other end, and it
#: is deliberately a second constant rather than its complement: a platform can be somebody
#: else's community without being cross-post restricted, or the reverse, and collapsing the two
#: would tie an anti-spam rule to a promotional-clearance rule that happens to agree today.
#:
#: X is absent on purpose. An X destination is an account the organisation owns, so it looks like
#: it belongs here, but posting identical text from several accounts is the coordinated-duplicate
#: behaviour X's platform-manipulation policy names specifically. Owning the accounts is what
#: makes it a violation rather than what excuses it.
#:
#: Facebook Pages, Instagram accounts and Threads profiles are the organisation's own surfaces,
#: the same as a Discord channel: announcing one thing on your Page and your Instagram is
#: ordinary publishing. They are listed for that reason and not because Meta is lenient -- the
#: `same_place` half of `duplicate_block` still refuses a repeat to any one of them.
OWNED_CHANNEL_PLATFORMS: frozenset[str] = frozenset({
    "discord", "telegram", "facebook", "instagram", "threads"})


def restricts_cross_posting(platform: str) -> bool:
    """Whether the same text reaching two of this platform's destinations is mass cross-posting."""
    return platform not in OWNED_CHANNEL_PLATFORMS


def pre_publish_block(target: dict, dest: dict | None, *, promotional: bool | None = None) -> str:
    """Why this target must not reach this destination right now, or an empty string.

    The single call every provider makes before touching a platform. It exists because the two
    gates below were written, tested and then not wired in: `destination_block` and
    `duplicate_block` were reachable only from the dashboard, so a publish could proceed to a
    destination nobody had confirmed. One helper called from one place in each provider is what
    makes the rule enforced rather than available.

    `dest` is None for every target created before destinations existed. Those publish through
    the account's single configured channel, which has no community record to check, so the
    guard is a no-op rather than a refusal -- refusing would break the path this feature promised
    not to disturb.

    `promotional` defaults to the platform's own answer from
    `needs_promotional_clearance`, so a caller that does not care gets the same gate the publish
    path will apply. Passing it explicitly is for the rare caller that genuinely knows better.
    """
    if dest is None:
        return ""
    if promotional is None:
        promotional = needs_promotional_clearance(dest["platform"])
    blocked = destination_block(dest, promotional=promotional)
    if blocked:
        return blocked
    return duplicate_block(target["org_id"], dest, target.get("body") or "")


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

    THE SECOND RULE APPLIES TO OTHER PEOPLE'S COMMUNITIES, NOT TO YOUR OWN CHANNELS.

    It is skipped for `OWNED_CHANNEL_PLATFORMS`. Part 4.4 is about imposing the same promotional
    text on several communities that did not ask for it; an organisation announcing one thing in
    its own Discord server's #announcements and #product channels is not doing that, and treating
    it as spam made a normal announcement impossible. Selecting several of your own channels for
    one post published to the first and parked the rest as `blocked`, telling the operator to
    "write copy that addresses #product specifically" -- advice that makes sense for a subreddit
    and none at all for your own server.

    **The first rule still applies everywhere, including owned channels.** The same text twice to
    one channel is a mistake on any platform, and that is the check that catches a double publish.
    Only the cross-destination half is relaxed.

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
    # Checked after the same-place rule, never before it, so a double publish to one owned channel
    # is still refused. The carve-out is only about the *other* destinations on this platform.
    if not restricts_cross_posting(dest["platform"]):
        return ""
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


# ---------------------------------------------------------------------------------------------
# attribution
# ---------------------------------------------------------------------------------------------

#: `utm_medium` for everything this module publishes. Fixed, because these are organic posts to
#: the company's own channels and communities: calling them anything else would misreport the
#: channel in every downstream report.
UTM_MEDIUM = "organic_social"


def utm_url(base_url: str, target: dict, dest: dict | None = None,
            account: dict | None = None) -> str:
    """A tracked URL carrying the platform, the account identity and the destination.

    Requirement 12.4: attribution has to preserve *which* platform and *which* account produced
    a click, because the three marketing identities exist precisely so their performance can be
    compared. So `utm_source` is the platform, `utm_content` is the destination, and the identity
    rides in `utm_term` when one is recorded.

    **This is never applied to a body automatically.** Rewriting approved text to inject a link
    would publish something the reviewer did not see, which is the one thing the gate exists to
    prevent. The composer and the export page offer this for an operator to paste in *before*
    approval, and `social_platform_targets.tracked_url` records what was offered so the click
    data can be joined back to the destination.

    Existing query parameters on `base_url` are preserved; existing `utm_*` parameters are
    replaced, so calling this twice is safe and does not accumulate duplicates.
    """
    import urllib.parse

    if not base_url:
        return ""
    parsed = urllib.parse.urlsplit(base_url)
    existing = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                if not k.startswith("utm_")]

    platform = target.get("platform") or ""
    campaign = _campaign_slug(target)
    params = [("utm_source", platform), ("utm_medium", UTM_MEDIUM)]
    if campaign:
        params.append(("utm_campaign", campaign))
    if dest:
        params.append(("utm_content", _slug(dest.get("destination_name")
                                            or dest.get("external_destination_id") or "")))
    identity = (account or {}).get("identity_key") or (dest or {}).get("identity_key") or ""
    if identity:
        params.append(("utm_term", _slug(identity)))

    query = urllib.parse.urlencode(existing + [(k, v) for k, v in params if v])
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))


def _campaign_slug(target: dict) -> str:
    """A stable campaign name for the parent item.

    The item id is included rather than only the title, because two campaigns are routinely
    titled the same thing a month apart and a report that merges them is worse than one with an
    ugly slug.
    """
    row = one("SELECT id, title FROM social_content_items WHERE id = %s",
              (target.get("item_id"),))
    if row is None:
        return ""
    slug = _slug(row["title"])
    return f"{slug}-{row['id']}" if slug else f"item-{row['id']}"


def _slug(text: str) -> str:
    import re
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", (text or "").lower())).strip("-")[:60]


def set_tracked_url(target_id: int, org_id: int, url: str) -> None:
    """Record the tracked link offered for this destination."""
    q("""UPDATE social_platform_targets SET tracked_url = %s, updated_at = now()
          WHERE id = %s AND org_id = %s""", (url[:1000], target_id, org_id))


def redirect_url(target_id: int, org_id: int, base_url: str) -> str:
    """A `/s/<target>` link that records the click and then forwards to `base_url`.

    The alternative is handing out the UTM-tagged destination URL directly and reading clicks
    out of whatever web analytics the site has. That works, and it is why `tracked_url` exists --
    but it cannot answer "which of the three identities produced this click" without the
    analytics tool being configured to keep `utm_term`, which is outside this application.

    A redirect through here records the click against the destination row, so the answer is in
    the same database as the post.
    """
    from ..common import APP_URL

    base = (os.getenv("GROWTH_PUBLIC_URL") or APP_URL or "").rstrip("/")
    if not base:
        return base_url
    return f"{base}/s/{target_id}"


def record_click(target_id: int, *, params: dict, ip_hash: str = "",
                 ua_hash: str = "") -> dict | None:
    """Record one click from a social destination. Returns the row, or None when unknown.

    The UTM values stored are the ones that *arrived*, not the ones `utm_url` would have built.
    An operator who edited the link by hand is the interesting case, and storing the generated
    values would hide exactly that.
    """
    target = one("""SELECT t.id, t.org_id, t.platform, t.item_id, t.tracked_url,
                           d.destination_name, a.identity_key
                      FROM social_platform_targets t
                 LEFT JOIN social_destinations d ON d.id = t.destination_id
                 LEFT JOIN social_accounts a ON a.id = t.account_id
                     WHERE t.id = %s""", (target_id,))
    if target is None:
        return None
    click_id = secrets.token_urlsafe(12)
    return one("""INSERT INTO social_clicks
                    (id, org_id, target_id, platform, item_id, destination_name, identity_key,
                     utm_source, utm_medium, utm_campaign, utm_content, utm_term,
                     ip_hash, ua_hash)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
               (click_id, target["org_id"], target["id"], target["platform"],
                target["item_id"], (target["destination_name"] or "")[:200],
                (target["identity_key"] or "")[:80],
                str(params.get("utm_source") or "")[:120],
                str(params.get("utm_medium") or "")[:120],
                str(params.get("utm_campaign") or "")[:200],
                str(params.get("utm_content") or "")[:200],
                str(params.get("utm_term") or "")[:120],
                ip_hash or None, ua_hash or None))


def click_counts(org_id: int, *, days: int = 30) -> dict[int, int]:
    """Clicks per target in the window. `target_id -> count`.

    One query for the whole analytics page rather than a count per row, for the same reason
    `published_with_metrics` uses a LATERAL join: a per-row count is a hundred round trips on a
    busy month.
    """
    rows = q("""SELECT target_id, count(*) AS n FROM social_clicks
                 WHERE org_id = %s AND target_id IS NOT NULL
                   AND created_at > now() - make_interval(days => %s)
              GROUP BY target_id""", (org_id, max(1, days)))
    return {row["target_id"]: int(row["n"]) for row in rows}


# ---------------------------------------------------------------------------------------------
# destination groups
# ---------------------------------------------------------------------------------------------

def create_group(org_id: int, name: str, description: str, actor: dict | None) -> dict:
    """A named working set of destinations. Raises ValueError on a duplicate or empty name."""
    name = (name or "").strip()
    if not name:
        raise ValueError("A group needs a name.")
    if len(name) > 80:
        raise ValueError("A group name is at most 80 characters.")
    existing = one("""SELECT id FROM social_destination_groups
                       WHERE org_id = %s AND lower(name) = lower(%s)""", (org_id, name))
    if existing is not None:
        raise ValueError(f"A group called '{name}' already exists. Rename or edit that one.")
    return one("""INSERT INTO social_destination_groups (org_id, name, description, created_by)
                  VALUES (%s,%s,%s,%s) RETURNING *""",
               (org_id, name, (description or "").strip()[:500],
                actor["id"] if actor else None))


def list_groups(org_id: int) -> list[dict]:
    """Every group with its member count, for the listing. One query, not one per group."""
    return q("""SELECT g.*, count(m.destination_id) AS members
                  FROM social_destination_groups g
             LEFT JOIN social_destination_group_members m ON m.group_id = g.id
                 WHERE g.org_id = %s
              GROUP BY g.id
              ORDER BY g.name""", (org_id,))


def group(group_id: int, org_id: int) -> dict | None:
    """One group, scoped. `org_id` is in the WHERE rather than checked afterwards."""
    return one("""SELECT * FROM social_destination_groups WHERE id = %s AND org_id = %s""",
               (group_id, org_id))


def group_destinations(group_id: int, org_id: int) -> list[dict]:
    """The destinations in a group, joined so the caller needs no second query.

    Ordered by platform then name, matching `list_destinations`, so a group reads the same way
    the full list does and an operator comparing the two is not re-sorting in their head.
    """
    return q("""SELECT d.*, a.display_name AS account_name, a.identity_key
                  FROM social_destination_group_members m
                  JOIN social_destinations d ON d.id = m.destination_id
                  JOIN social_accounts a ON a.id = d.social_account_id
                 WHERE m.group_id = %s AND m.org_id = %s
              ORDER BY d.platform, d.destination_name""", (group_id, org_id))


def set_group_members(group_id: int, org_id: int, destination_ids: list[int]) -> list[dict]:
    """Replace a group's membership. Returns the members, in selection order.

    Every id is re-read under this organisation before anything is written. The ids arrive from a
    form, and a destination belonging to another organisation would put their channel inside our
    operator's one-click selection -- which is the worst possible place for it, because the whole
    point of a group is that nobody re-reads the list before publishing.
    """
    wanted, seen = [], set()
    for raw in destination_ids or []:
        dest_id = int(raw)
        if dest_id not in seen:
            seen.add(dest_id)
            wanted.append(dest_id)

    if group(group_id, org_id) is None:
        raise ValueError("That group does not belong to this organisation.")
    if wanted:
        found = {row["id"] for row in q(
            "SELECT id FROM social_destinations WHERE id = ANY(%s) AND org_id = %s",
            (wanted, org_id))}
        missing = [d for d in wanted if d not in found]
        if missing:
            raise ValueError("No such destination in this organisation: "
                             + ", ".join(str(m) for m in missing) + ".")

    from ..db import tq, tx
    with tx() as c:
        tq(c, "DELETE FROM social_destination_group_members WHERE group_id = %s", (group_id,))
        for dest_id in wanted:
            tq(c, """INSERT INTO social_destination_group_members (group_id, destination_id,
                                                                   org_id)
                     VALUES (%s,%s,%s)""", (group_id, dest_id, org_id))
        tq(c, "UPDATE social_destination_groups SET updated_at = now() WHERE id = %s",
           (group_id,))
    return group_destinations(group_id, org_id)


def delete_group(group_id: int, org_id: int) -> bool:
    """Remove a group. The destinations and everything published through them are untouched.

    Deleting a group deletes a *selection*, which is why this is allowed at all: no campaign,
    approval or published post references it, and the membership rows go with it by CASCADE.
    """
    rows = q("""DELETE FROM social_destination_groups WHERE id = %s AND org_id = %s
                RETURNING id""", (group_id, org_id))
    return bool(rows)


# ---------------------------------------------------------------------------------------------
# media on a campaign
# ---------------------------------------------------------------------------------------------

#: Telegram's `sendMediaGroup` accepts 2 to 10 items. Ten is therefore the ceiling for the whole
#: application rather than a Telegram detail, because an item is one body of text published to
#: several platforms: allowing twelve here would mean a campaign that can be posted to one
#: destination and not another, decided by a limit nobody saw at compose time.
MAX_GROUP_ASSETS = 10


def assets_of(item_id: int) -> list[dict]:
    """Every media asset on a campaign, in album order. Empty when it has none.

    THE FALLBACK IS THE COMPATIBILITY STORY.

    `social_content_item_assets` is the ordered list, and it is empty for every item composed
    before migration 29. For those, the single `social_content_items.asset_id` is the answer, so
    an item published a month ago returns exactly what it returned then and no backfill was
    needed. `connectors._asset_of` still reads that column directly, which is why the column is
    kept in step with the first element rather than being abandoned.
    """
    rows = q("""SELECT a.* FROM social_content_item_assets ia
                  JOIN media_assets a ON a.id = ia.asset_id
                 WHERE ia.item_id = %s
              ORDER BY ia.ordinal, ia.id""", (item_id,))
    if rows:
        return rows
    single = one("""SELECT a.* FROM social_content_items i
                      JOIN media_assets a ON a.id = i.asset_id
                     WHERE i.id = %s""", (item_id,))
    return [single] if single else []


def set_assets(item_id: int, org_id: int, asset_ids: list[int]) -> list[dict]:
    """Replace a campaign's media list. Returns the assets in the order they will be posted.

    Writes the join table *and* `social_content_items.asset_id`, in one transaction. Both,
    because a connector that knows nothing about albums reads the column: leaving it stale would
    publish the old picture to X while Telegram got the new three, which is the kind of divergence
    nobody would think to look for.

    Refuses rather than trims. An operator who selected twelve charts chose twelve, and dropping
    two silently would publish an album missing the conclusion. The same goes for an id that is
    not this organisation's: that is either a bug or an attempt to read another tenant's library
    through a parameter, and both deserve an error.
    """
    wanted, seen = [], set()
    for raw in asset_ids or []:
        asset_id = int(raw)
        if asset_id not in seen:
            seen.add(asset_id)
            wanted.append(asset_id)
    if len(wanted) > MAX_GROUP_ASSETS:
        raise ValueError(
            f"{len(wanted)} files were chosen and a campaign accepts {MAX_GROUP_ASSETS}. "
            f"Telegram posts at most {MAX_GROUP_ASSETS} in one album, so the rest would have "
            f"nowhere to go. Split this into more than one campaign.")

    item = one("""SELECT id, org_id, video_project_id, draft_id FROM social_content_items
                   WHERE id = %s AND org_id = %s""", (item_id, org_id))
    if item is None:
        raise ValueError("That campaign does not belong to this organisation.")
    if wanted and (item["video_project_id"] or item["draft_id"]):
        # `social_content_items_one_source` enforces this at the column, but the database's
        # message names a constraint rather than explaining the conflict.
        raise ValueError("This campaign already draws its media from a video project or a "
                         "draft, so a file list cannot also be attached to it.")

    found = q("""SELECT id FROM media_assets WHERE id = ANY(%s) AND org_id = %s""",
              (wanted, org_id)) if wanted else []
    if len(found) != len(wanted):
        missing = sorted(set(wanted) - {row["id"] for row in found})
        raise ValueError(f"No such media in this organisation's library: "
                         f"{', '.join(str(m) for m in missing)}.")

    from ..db import tone, tq, tx
    with tx() as c:
        # Delete first, so a reorder does not collide with `uq_social_item_ordinal` partway
        # through. Inside the transaction nothing else observes the gap.
        tq(c, "DELETE FROM social_content_item_assets WHERE item_id = %s", (item_id,))
        for ordinal, asset_id in enumerate(wanted):
            tq(c, """INSERT INTO social_content_item_assets (org_id, item_id, asset_id, ordinal)
                     VALUES (%s,%s,%s,%s)""", (org_id, item_id, asset_id, ordinal))
        tone(c, """UPDATE social_content_items SET asset_id = %s, updated_at = now()
                    WHERE id = %s""", (wanted[0] if wanted else None, item_id))
    return assets_of(item_id)


# ---------------------------------------------------------------------------------------------
# metrics
# ---------------------------------------------------------------------------------------------

def record_metrics(target: dict, result: Metrics) -> dict | None:
    """Store one collection for one target, available or not.

    An unavailable result is stored rather than skipped. That is the point: a row saying "X does
    not expose this on the current access tier" is the answer to "why is this column empty", and
    without it the dashboard has to choose between inventing a zero and showing nothing with no
    explanation.
    """
    return one("""INSERT INTO social_post_metrics
                    (org_id, target_id, platform, available, unavailable_reason, metrics)
                  VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
               (target["org_id"], target["id"], target["platform"], bool(result.available),
                (result.reason or "")[:1000], json.dumps(_clean_metrics(result.values))))


def _clean_metrics(values: dict) -> dict:
    """Integers only, so a provider cannot store a string where a number is read."""
    out = {}
    for key, value in (values or {}).items():
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            out[str(key)[:60]] = int(value)
    return out


def latest_metrics(target_id: int) -> dict | None:
    """The most recent collection for a target, or None when nobody has looked."""
    return one("""SELECT * FROM social_post_metrics WHERE target_id = %s
                   ORDER BY collected_at DESC LIMIT 1""", (target_id,))


def published_with_metrics(org_id: int, *, platform: str = "", days: int = 30,
                           limit: int = 200) -> list[dict]:
    """Published destinations with their latest collection attached, newest first.

    One query with a LATERAL join rather than N queries from the page, because the analytics
    screen lists every published destination and a per-row lookup would be a hundred round trips
    on a busy month.

    `collected_at IS NULL` is kept in the result rather than filtered out. That is the third
    state requirement 12.2 needs: not an available zero, not an unavailable metric, but *nobody
    has looked yet*. A page that dropped those rows would silently under-report what has been
    published.
    """
    sql = ["""SELECT t.id, t.platform, t.status, t.published_at, t.external_url, t.tracked_url,
                     i.id AS item_id, i.title AS item_title,
                     d.destination_name, a.identity_key,
                     m.available, m.unavailable_reason, m.metrics, m.collected_at
                FROM social_platform_targets t
                JOIN social_content_items i ON i.id = t.item_id
           LEFT JOIN social_destinations d ON d.id = t.destination_id
           LEFT JOIN social_accounts a ON a.id = t.account_id
           LEFT JOIN LATERAL (
                  SELECT available, unavailable_reason, metrics, collected_at
                    FROM social_post_metrics mm
                   WHERE mm.target_id = t.id
                ORDER BY mm.collected_at DESC LIMIT 1
                ) m ON true
               WHERE t.org_id = %s AND t.status = 'published'
                 AND t.published_at > now() - make_interval(days => %s)"""]
    params: list = [org_id, max(1, days)]
    if platform:
        sql.append("AND t.platform = %s")
        params.append(platform)
    sql.append("ORDER BY t.published_at DESC LIMIT %s")
    params.append(max(1, limit))
    return q(" ".join(sql), tuple(params))


def metric_totals(rows: list[dict]) -> dict[str, dict]:
    """Per-platform totals, counting what was measurable separately from what was not.

    Returns `platform -> {"measured": n, "unavailable": n, "unlooked": n, "values": {...}}`.

    The three counts are the point. A platform showing `{"likes": 40}` across two measured posts
    and eight unavailable ones is a very different fact from forty likes across ten, and a total
    that hid the denominator would be the fabricated analytic requirement 12.2 forbids. Values
    are summed only across rows that actually reported them.
    """
    out: dict[str, dict] = {}
    for row in rows:
        bucket = out.setdefault(row["platform"],
                               {"measured": 0, "unavailable": 0, "unlooked": 0, "values": {}})
        if row["collected_at"] is None:
            bucket["unlooked"] += 1
            continue
        if not row["available"]:
            bucket["unavailable"] += 1
            continue
        bucket["measured"] += 1
        for key, value in (row["metrics"] or {}).items():
            if isinstance(value, int):
                bucket["values"][key] = bucket["values"].get(key, 0) + value
    return out


def collect_metrics(target: dict) -> Metrics:
    """Ask the platform what this post did, through its provider.

    A platform with no provider, no metrics callable, or a provider that is not ready all produce
    an *unavailable* result with the reason, never an empty success. Each of those is a different
    sentence an operator may need to read.
    """
    provider = PROVIDERS.get(target["platform"])
    if provider is None:
        return Metrics(False, f"No {target['platform']} provider is registered.")
    if provider.metrics is None:
        return Metrics(False, (f"{provider.label} exposes no engagement metrics this application "
                               f"can read."))
    if provider.readiness is not None:
        ready = provider.readiness()
        if not ready.ok:
            return Metrics(False, f"{provider.label} is not configured: {ready.detail}")
    try:
        return provider.metrics(target, destination_of(target))
    except Exception as exc:
        return Metrics(False, f"The collection failed: {type(exc).__name__}: {exc}")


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
