"""Group chat: the permission model and the configuration it is answered against.

This module holds Module 1 of the chat and marketplace feature. The reads, writes, routes,
search and background jobs land in later tasks; what is here is the part everything else is
answered from, and it is deliberately data rather than code.

Requirement 3 is the requirement with the most ways to be subtly wrong -- three group roles,
four capabilities, four owner-reserved actions, one platform-owner exception and a policy flag --
so it is expressed the way `tasks.TRANSITIONS` and `tasks.check_transition` express the task
state machine: one table, one function that reads it, and a renderer that derives its controls
from that same function. A control therefore cannot appear for an action the handler refuses
(R3.15), because both answers come from the same lookup.

Three decisions are worth stating before the code, because each one looks like an omission.

**Platform rank grants no group capability.** An organisation `admin` who is a plain member of a
group holds exactly what a plain member holds (R3.14, A9). `capabilities_of` takes the acting
user only so the Platform_Owner oversight set can be answered by the same function; the rank is
not an input to the derivation. The single exception is the Platform_Owner oversight and recovery
set of Requirement 4, which is audited under R4.2 and disclosed to members under R4.3. Group
roles are per-group, and the three of them -- `owner`, `administrator`, `member` -- have nothing
to do with the five Platform_Role ranks in `auth.ROLE_RANK`.

**A refusal carries its own HTTP status.** `tasks.check_transition` returns `(bool, str)` and
every caller raises 403. Chat cannot do that: R3.18 requires 404 for a non-member, R3.7 requires
403 for a missing capability, R5.4 requires 409 for an archived group and R2.7 requires 409 for
the member cap. Folding those into one status would contradict whichever requirement names the
other, so the status travels with the answer in `Decision` and the tests assert on both.

**A group's status refuses in its own words.** An archived group gets "this group is archived",
not "you lack a capability", because the second sentence sends the reader looking for a
capability grant that would not help. `STATUS_REFUSAL` holds that answer once; `status_hint` on
a row overrides it where the action deserves a sentence of its own.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone

from fastapi import APIRouter

from .auth import ROLE_RANK
from .db import one

#: Empty for now. Declared here from the first task so the module is importable and mountable;
#: the routes are added later and `main.py` includes the router later still.
router = APIRouter(tags=["chat"])

TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")


def _env_int(name: str, default: int, low: int, high: int) -> int:
    """One configuration integer, tolerant of an empty value and clamped to its stated range.

    Two failure modes this exists for, both already paid for in this repository. A copied `.env`
    carries `CHAT_EDIT_WINDOW_SECONDS=` with nothing after the equals sign, and `int("")` raises
    at import time, which would take every route in the application down with it -- the same
    trap `scripts/sync_env_example.py` records for its numeric extras. And a value outside the
    range its requirement states (R6.8's 0 to 86,400, R15, R16.5's 30 to 3,650) is a typo rather
    than an instruction, so it is clamped to the nearest accepted value rather than honoured.
    """
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(low, min(high, value))


# ---------------- configuration (R6.8, R15.8, R16.5, A6, A7) ----------------

#: How long after posting an author may still replace or withdraw their own message. Both
#: default to 900 seconds and both accept 0 to 86,400 (R6.8, A6). **Zero disables the author
#: route entirely**: no edit at all under R6.9, and no author deletion under R6.10, which leaves
#: `moderate_messages` as the only way a message comes down. Moderation removal has no window at
#: all, because the content a moderator removes is usually older than any author window (A6).
EDIT_WINDOW_S = _env_int("CHAT_EDIT_WINDOW_SECONDS", 900, 0, 86_400)
DELETE_WINDOW_S = _env_int("CHAT_DELETE_WINDOW_SECONDS", 900, 0, 86_400)

#: The polling interval the group view aims for, and the inactivity after which it stops asking.
#: R10.2 fixes the band at 1 to 2 seconds measured between the server's receipt timestamps, so
#: the interval is clamped into that band rather than trusted; R10.5 fixes the idle stop at ten
#: minutes, after which the view renders `Resume updates`.
POLL_INTERVAL_MS = _env_int("CHAT_POLL_INTERVAL_MS", 1250, 1000, 2000)
IDLE_STOP_S = _env_int("CHAT_IDLE_STOP_SECONDS", 600, 1, 86_400)

MESSAGE_PAGE = 100                   # messages per group-view page (R5.8)
UPDATE_PAGE = 200                    # messages per incremental update response (R10.3, R10.8)
MAX_ATTACHMENTS_PER_MESSAGE = 5      # R8.5, held by chat_attachments_seq_cap
MAX_LIVE_MEMBERS = 200               # R2.7, counted inside the group row lock
MAX_PINS = 20                        # R9.12, counted inside the group row lock

#: Exactly six, and the only six (R9.6). The vocabulary is closed here and in the CHECK
#: constraint on `chat_reactions.reaction_key`, and nowhere else.
REACTION_KEYS: tuple[str, ...] = ("up", "down", "heart", "celebrate", "eyes", "question")

#: How long a deleted group stays recoverable by the Platform_Owner before the sweep purges its
#: content (A7, R4.5, R16.4). Rendered on the group information screen under R16.12.
DELETION_GRACE_DAYS = 30

#: Chat retention is an organisation setting rather than an environment variable, because R16.5
#: states a default and a per-organisation range. The range is mirrored by the
#: `organisations_chat_retention_range` CHECK in `016_chat.sql`, so these three numbers and that
#: constraint have to agree.
RETENTION_DAYS_DEFAULT = 365
RETENTION_DAYS_MIN = 30
RETENTION_DAYS_MAX = 3650

#: Bounds that mirror the column CHECKs in `016_chat.sql` one for one, so the Python refusal and
#: the constraint cannot disagree: `chat_groups_name_len`, `chat_groups_desc_len`,
#: `chat_messages_body_len` and `chat_messages_removal_reason`. Python refuses first with the
#: requirement's sentence; the constraint is what stops a second writer bypassing it.
NAME_MIN_CHARS = 1                   # R1.2, after whitespace trimming
NAME_MAX_CHARS = 80                  # R1.2
DESCRIPTION_MAX_CHARS = 500          # R1.5
BODY_MAX_CHARS = 4000                # R5.3, after whitespace trimming
MODERATION_REASON_MIN_CHARS = 10     # R7.2


# ---------------- rate limits, as data (R15) ----------------

#: What a limit measures. A `count` limit is one indexed count of rows inside a window; the
#: `duplicate` limit is R15.6's identical-body suppression, which is not a count at all, and
#: this field exists so the enforcement branches on the kind rather than on the key.
COUNT_LIMIT = "count"
DUPLICATE_LIMIT = "duplicate"

#: What the window is measured within. Every limit is counted against the acting user and the
#: Session_Org and never against the client IP (R15.7) -- this application authenticates with a
#: cookie session, so the user identifier is the thing that is actually known, and an IP is
#: shared by everyone behind one office connection.
SCOPE_GROUP = "group"
SCOPE_ORG = "org"


@dataclass(frozen=True, slots=True)
class Limit:
    """One rate limit: what it counts, how many it admits and over how long."""

    key: str
    label: str
    #: Events admitted inside the window. For a `duplicate` limit this is the single identical
    #: body, so the threshold is not configurable and only the window is.
    max_events: int
    window_s: int
    scope: str
    #: The configuration variable the limit was read from (R15.8). Carried rather than derived
    #: so an operator reading a refusal has a name to grep for, and so the `.env.example` block
    #: has one source.
    env: str
    kind: str = COUNT_LIMIT


#: The six limits of R15.1 to R15.6, each read from its own configuration variable whose default
#: equals the value the requirement states (R15.8). Every one applies to every Platform_Role
#: including `owner` (R15.10): the platform owner's authority is oversight and recovery, not a
#: licence to flood a group.
#:
#: Each count is served by an index declared in `016_chat.sql`, named here so the next reader can
#: check that the count and the index still match:
#:   messages_per_group, messages_per_org, duplicate_body -> idx_chat_messages_author_recent
#:   uploads                                              -> idx_chat_attachments_uploader
#:   groups_created                                       -> idx_chat_groups_creator
#:   memberships_added                                    -> idx_chat_members_added_by
LIMITS: dict[str, Limit] = {
    "messages_per_group": Limit(
        "messages_per_group", "Messages in one group", scope=SCOPE_GROUP,
        max_events=_env_int("CHAT_LIMIT_MESSAGES_PER_GROUP", 20, 1, 10_000),
        window_s=60, env="CHAT_LIMIT_MESSAGES_PER_GROUP"),                          # R15.1
    "messages_per_org": Limit(
        "messages_per_org", "Messages across the organisation", scope=SCOPE_ORG,
        max_events=_env_int("CHAT_LIMIT_MESSAGES_PER_ORG", 200, 1, 100_000),
        window_s=3600, env="CHAT_LIMIT_MESSAGES_PER_ORG"),                          # R15.2
    "uploads": Limit(
        "uploads", "Attachment uploads", scope=SCOPE_ORG,
        max_events=_env_int("CHAT_LIMIT_UPLOADS", 10, 1, 10_000),
        window_s=600, env="CHAT_LIMIT_UPLOADS"),                                    # R15.3
    "groups_created": Limit(
        "groups_created", "Groups created", scope=SCOPE_ORG,
        max_events=_env_int("CHAT_LIMIT_GROUPS_CREATED", 5, 1, 10_000),
        window_s=86_400, env="CHAT_LIMIT_GROUPS_CREATED"),                          # R15.4
    "memberships_added": Limit(
        "memberships_added", "Members added", scope=SCOPE_ORG,
        max_events=_env_int("CHAT_LIMIT_MEMBERSHIPS_ADDED", 100, 1, 100_000),
        window_s=3600, env="CHAT_LIMIT_MEMBERSHIPS_ADDED"),                         # R15.5
    "duplicate_body": Limit(
        "duplicate_body", "Repeated message", scope=SCOPE_GROUP, kind=DUPLICATE_LIMIT,
        max_events=1,
        window_s=_env_int("CHAT_DUPLICATE_SUPPRESSION_SECONDS", 30, 0, 86_400),
        env="CHAT_DUPLICATE_SUPPRESSION_SECONDS"),                                  # R15.6
}


# ---------------- the organisation policy (R3.12, R16.5) ----------------

@dataclass(frozen=True, slots=True)
class Policy:
    """The two organisation settings chat reads, in `publishing.Policy`'s shape."""

    ownership_transfer: bool
    retention_days: int


def policy(org_id: int) -> Policy:
    """The chat policy of one organisation, with a safe answer for a missing row.

    `ownership_transfer` falls back to false, which is the strictest value and the same
    convention `publishing.policy` follows for `auto_publish_enabled`: a missing organisation row
    must never be the reason a group changed hands (R3.12, A10).

    `retention_days` falls back to the documented 365 rather than to the shorter end of R16.5's
    range, because for retention the destructive direction is the short one. A missing row
    answering 30 would hand the sweep a horizon nobody configured and purge eleven months of
    history; answering 365 holds content that someone can still shorten deliberately.
    """
    row = one("""SELECT chat_ownership_transfer_enabled, chat_retention_days
                   FROM organisations WHERE id = %s""", (org_id,))
    if row is None:
        return Policy(ownership_transfer=False, retention_days=RETENTION_DAYS_DEFAULT)
    return Policy(
        # R3.12: an absent value of the flag is false, which `bool(None)` already is.
        ownership_transfer=bool(row["chat_ownership_transfer_enabled"]),
        retention_days=int(row["chat_retention_days"] or RETENTION_DAYS_DEFAULT),
    )


# ---------------- the permission model, as data (R3) ----------------

#: Per-group roles, and the only three (R3.1). Unrelated to the five Platform_Role ranks in
#: `auth.ROLE_RANK`: a group `owner` is the owner of that group and nothing else, and an
#: organisation `owner` is a Platform_Owner and a plain member of any group they join.
GROUP_ROLES: tuple[str, ...] = ("owner", "administrator", "member")

GROUP_ROLE_LABEL = {
    "owner": "Owner",
    "administrator": "Administrator",
    "member": "Member",
}

#: Exactly four, and the only four (R3.3). The vocabulary is closed here, in the CHECK
#: constraint on `chat_group_capabilities.capability`, and nowhere else.
CAPABILITIES: tuple[str, ...] = (
    "manage_members", "manage_settings", "moderate_messages", "pin_messages")

CAPABILITY_LABEL = {
    "manage_members":    "Add and remove members",
    "manage_settings":   "Change the name and description",
    "moderate_messages": "Edit and remove other people's messages",
    "pin_messages":      "Pin and unpin messages",
}

#: The three group statuses, matching the CHECK on `chat_groups.status`. There is no `purged`
#: status: purging empties bodies and stamps `purged_at`, and a group whose content has been
#: purged is still a deleted group.
GROUP_STATUSES: tuple[str, ...] = ("active", "archived", "deleted")

GROUP_STATUS_LABEL = {
    "active": "Active",
    "archived": "Archived",
    "deleted": "Deleted",
}


@dataclass(frozen=True, slots=True)
class GroupAction:
    """One thing a user can try to do in a group, and what it takes."""

    key: str
    label: str
    #: The Group_Capability this action requires, or None for an action every Live_Member may
    #: perform (R3.9) or an action governed by owner_only / platform_owner.
    capability: str | None = None
    #: Reserved to the Group_Owner and conferrable by no capability grant (R3.4).
    owner_only: bool = False
    #: Reserved to a Platform_Owner, and the single exception to "platform rank grants no group
    #: capability" (R3.14, R4). An action with this set does not require live membership.
    platform_owner: bool = False
    #: Group_Status values in which the action is accepted. `active` only for everything that
    #: writes content (R5.4), wider for reads and for status changes themselves.
    statuses: frozenset[str] = frozenset({"active"})
    #: Minimum Platform_Role rank, from auth.ROLE_RANK. 2 for group creation (A8), 1 otherwise.
    min_rank: int = 1
    #: Refusal text keyed by the current Group_Status, where the status deserves its own
    #: sentence -- an archived group gets "this group is archived", not "you lack a capability".
    #: A status absent from here falls back to `STATUS_REFUSAL`.
    status_hint: dict[str, str] = field(default_factory=dict)


#: Every authorisation question in Module 1, as rows. A key absent from this table is not an
#: action, which is what makes "may I" a lookup rather than a chain of ifs across the handlers.
GROUP_ACTIONS: dict[str, GroupAction] = {
    # Participation: R3.9 grants these to every Live_Member regardless of role or capability.
    "post_message":     GroupAction("post_message", "Post", None),
    "upload_attachment": GroupAction("upload_attachment", "Attach a file", None),
    "react":            GroupAction("react", "React", None),
    "edit_own":         GroupAction("edit_own", "Edit", None),
    "delete_own":       GroupAction("delete_own", "Delete", None),
    "read":             GroupAction("read", "Open", None,
                                    statuses=frozenset({"active", "archived"})),
    "search":           GroupAction("search", "Search", None,
                                    statuses=frozenset({"active", "archived"})),
    # Leaving (R2.8). No capability and no role: every Live_Member may end their own membership,
    # including an administrator. Readable in an `archived` group as well as an `active` one,
    # because leaving adds no content and R5.4's refusal is about content.
    #
    # This row exists for a reason worth stating, because the table shipped without it. The
    # table is the single place any authorisation question is answered, and
    # `available_group_actions` derives the rendered controls from it. Carrying the leave rule as
    # branching logic inside `leave_group` instead would put permission logic in two places and
    # make Property 3 -- no control is rendered for an action the handler would refuse --
    # unprovable for the Leave control alone, which is exactly the defect the table prevents.
    # Design §1 step 8 already names "the leaver" among the action-specific preconditions, so the
    # row closes a gap in the declared table rather than widening the design.
    "leave":            GroupAction("leave", "Leave group", None,
                                    statuses=frozenset({"active", "archived"})),
    # Capability-gated: R3.3 names exactly which capability each one needs.
    "add_member":       GroupAction("add_member", "Add member", "manage_members"),
    "remove_member":    GroupAction("remove_member", "Remove member", "manage_members"),
    "edit_settings":    GroupAction("edit_settings", "Edit group", "manage_settings"),
    "moderate_message": GroupAction("moderate_message", "Remove message",
                                    "moderate_messages"),
    "pin":              GroupAction("pin", "Pin", "pin_messages"),
    "unpin":            GroupAction("unpin", "Unpin", "pin_messages"),
    # Owner-reserved: R3.4. No capability grant confers any of these.
    "appoint_admin":    GroupAction("appoint_admin", "Make administrator", owner_only=True),
    "revoke_admin":     GroupAction("revoke_admin", "Revoke administrator", owner_only=True),
    "archive":          GroupAction("archive", "Archive group", owner_only=True),
    "unarchive":        GroupAction("unarchive", "Reopen group", owner_only=True,
                                    statuses=frozenset({"archived"}),            # R16.2
                                    status_hint={"active": "This group is already active."}),
    "delete":           GroupAction("delete", "Delete group", owner_only=True,
                                    statuses=frozenset({"active", "archived"})),
    # Ownership transfer: owner-reserved AND policy-gated (R3.10, R3.11, A10).
    "transfer_ownership": GroupAction("transfer_ownership", "Transfer ownership",
                                      owner_only=True),
    # Platform owner oversight and recovery: R4, the single exception to R3.14.
    "oversight_list":   GroupAction("oversight_list", "All groups", platform_owner=True,
                                    statuses=frozenset({"active", "archived", "deleted"})),
    "oversight_read":   GroupAction("oversight_read", "Read group", platform_owner=True,
                                    statuses=frozenset({"active", "archived", "deleted"})),
    "reassign_owner":   GroupAction("reassign_owner", "Reassign owner", platform_owner=True,
                                    statuses=frozenset({"active", "archived"}),
                                    status_hint={"deleted": "This group is deleted. Restore "
                                                            "it first, then reassign its "
                                                            "owner."}),
    "restore":          GroupAction("restore", "Restore group", platform_owner=True,
                                    statuses=frozenset({"deleted"}),
                                    status_hint={
                                        "active": "This group is not deleted, so there is "
                                                  "nothing to restore.",
                                        "archived": "This group is archived rather than "
                                                    "deleted. Its owner can reopen it.",
                                    }),
}


@dataclass(frozen=True, slots=True)
class Decision:
    """The answer to one authorisation question, with the status the route should raise.

    `tasks.check_transition` returns `(bool, str)` and its callers always raise 403. Chat cannot:
    R3.18 requires 404 for a non-member, R3.7 requires 403 for a missing capability, R5.4
    requires 409 for an archived group and R2.7 requires 409 for the member cap. Folding those
    into one status would contradict the requirement that names the other one, so the status
    travels with the answer and a test asserts on both.
    """

    ok: bool
    status: int = 200
    message: str = ""


#: The exact sentence R2.5, R3.18 and R5.5 require, and the only thing a user outside a group is
#: told about it. Not "forbidden": a group this user is not a live member of does not exist as
#: far as they are concerned, and saying otherwise confirms an identifier they should not be able
#: to probe. The same sentence answers every Platform_Role rank from 1 to 5 (R3.18).
NO_SUCH_GROUP = "No such group."

#: What a group's own status refuses with, for an action that status does not allow. A `Decision`
#: rather than a bare sentence so the status code and the text cannot drift apart.
#:
#: The `deleted` row carries R5.5's 404, which is addressed to users whose Platform_Role is not
#: `owner`. A Platform_Owner action under R4 refuses a `deleted` group with 409 and the row's own
#: `status_hint` instead, because telling the one person who can restore the group that it does
#: not exist would deny them the recovery path Requirement 4 exists to give them.
STATUS_REFUSAL: dict[str, Decision] = {
    "archived": Decision(False, 409, "This group is archived. Its history stays readable, but "
                                     "nothing can be added to it until its owner reopens it."),
    "deleted": Decision(False, 404, NO_SUCH_GROUP),
}


#: A Platform_Owner action on a `deleted` group refuses with **409 and its own sentence, never
#: 404**, which is why `STATUS_REFUSAL["deleted"]` is not the whole answer. Telling the one
#: person who can restore a group that the group does not exist would deny them the recovery
#: path Requirement 4 exists to give them (R4.5, R4.7). Every `platform_owner` row either admits
#: `deleted` or carries its own `status_hint` for it; this is the fallback if a later row does
#: neither.
DELETED_FOR_PLATFORM_OWNER = "This group is deleted. Restore it first, then try this again."

#: The platform role the four `platform_owner` rows require: rank 5 in `auth.ROLE_RANK`, and the
#: only platform rank that confers anything at all inside a group (R4.6, R4.7, R3.14, A9).
PLATFORM_OWNER_ROLE = "owner"

#: Role name by rank, so a refusal naming a `min_rank` floor can name the role rather than the
#: number. Derived from `auth.ROLE_RANK`, so a rank added there is named here without an edit.
_ROLE_AT_RANK: dict[int, str] = {rank: role for role, rank in ROLE_RANK.items()}

#: The strictest policy, used when a caller passes none. `check_group_action` is pure -- its
#: property test runs with no database at all -- so it cannot read the organisation row itself,
#: and a missing or unpassed policy must never be the reason a group changed hands (R3.12, A10).
STRICT_POLICY = Policy(ownership_transfer=False, retention_days=RETENTION_DAYS_DEFAULT)

#: Actions refused by an organisation policy flag rather than by a role or a capability (R3.11).
#: A set rather than a `GroupAction` field because exactly one row is in it: a field carried by
#: every row to say something about one of them is a field the next reader checks 24 times.
POLICY_GATED_ACTIONS = frozenset({"transfer_ownership"})

#: Actions whose own precondition is a reason the other party will read (R7.2). The shape
#: `tasks.Transition.requires_reason` established: `available_group_actions` passes a placeholder
#: so the control renders, the form collects the real reason, and the write re-checks it.
REASON_ACTIONS = frozenset({"moderate_message"})
_REASON_PLACEHOLDER = "x" * MODERATION_REASON_MIN_CHARS

#: Actions that name another member, and require that member to hold a live membership of this
#: group (R3.16, R4.4). `add_member` is deliberately absent: its target must *not* be a member
#: yet, and R2.1/R2.2's "active user of the Session_Org" is a database question that belongs to
#: `add_member` itself rather than to a pure function.
TARGET_LIVE_MEMBER_ACTIONS = frozenset({
    "remove_member", "appoint_admin", "revoke_admin", "transfer_ownership", "reassign_owner"})

#: Actions R3.16 refuses when the named member is the acting Group_Owner. `reassign_owner` is
#: absent on purpose: a Platform_Owner who is a Live_Member reassigning the group to themselves
#: is a legitimate recovery under R4.4, and the "another Live_Member" there is measured against
#: the current owner rather than against the actor.
SELF_TARGET_REFUSED = frozenset({"appoint_admin", "revoke_admin", "transfer_ownership"})

#: The two author-window actions and the window each reads (R6.1, R6.5, R6.8, A6). Bound at
#: import, so a test that wants a different window passes `window_s=` to `check_group_action`
#: rather than reassigning `EDIT_WINDOW_S` -- which this dict would not see.
AUTHOR_WINDOWS: dict[str, int] = {
    "edit_own": EDIT_WINDOW_S,
    "delete_own": DELETE_WINDOW_S,
}

#: What a zero window refuses with. R6.9 requires the edit refusal to state that editing is
#: disabled for the organisation; R6.10 requires the delete refusal to name `moderate_messages`
#: as the remaining route to removal. Two sentences because the requirements ask for two.
WINDOW_DISABLED: dict[str, str] = {
    "edit_own": ("Editing a posted message is switched off for this organisation, so this "
                 "message can no longer be changed."),
    "delete_own": ("Deleting your own message is switched off for this organisation. A holder "
                   "of the moderate_messages capability can still remove a message."),
}

_WINDOW_VERB = {"edit_own": "edit", "delete_own": "delete"}


# ---------------- the three functions the rest of the module is answered from ----------------

def _group_id(group: dict | None) -> int | None:
    """This group's identifier, from either row shape.

    `get_group` selects `chat_groups.*`, so the key is `id`; the single-statement `membership`
    read selects `g.id AS group_id`, because a join carrying `m.user_id` cannot also carry a
    bare `id` without ambiguity. Both rows are passed here as `group`, and a comparison against
    the wrong key would silently compare against None.
    """
    if not group:
        return None
    gid = group.get("id")
    return gid if gid is not None else group.get("group_id")


def is_live_member(membership: dict | None) -> bool:
    """Whether this membership row is a live one.

    Three states collapse to false and they arrive differently: no row at all, a row from the
    `LEFT JOIN` in `membership()` whose `user_id` is NULL because this user was never added, and
    a row whose `ended_at` is set because the membership is now history (R2.5).
    """
    return bool(membership
                and membership.get("user_id") is not None
                and membership.get("ended_at") is None)


def is_group_owner(group: dict, membership: dict | None) -> bool:
    """Whether this membership is the Group_Owner of this group.

    R3.2 records ownership in two places -- one live membership whose `group_role` is `owner`,
    and `chat_groups.owner_user_id` -- and requires them to agree. Both halves are checked here
    rather than either one alone: if they ever disagree, two users each hold owner authority
    through a different half of the rule, and refusing both is the only direction that cannot
    hand a group to the wrong person. `uq_chat_members_one_owner` and `set_owner` as the sole
    writer are what keep the disagreement from arising.

    A group row with no `owner_user_id` key at all -- a dict assembled in a test rather than read
    from `chat_groups`, where the column is NOT NULL -- leaves the membership role deciding
    alone, because there is nothing to disagree with.
    """
    if not is_live_member(membership) or membership.get("group_role") != "owner":
        return False
    owner_id = group.get("owner_user_id") if group else None
    return owner_id is None or owner_id == membership["user_id"]


def capabilities_of(group: dict, membership: dict | None, user: dict | None = None
                    ) -> frozenset[str]:
    """The acting user's Group_Capability set for this group, at this moment (R3.14).

    Derived from the Group_Role and the recorded grant **for this group alone**. Platform rank is
    not an input: the `user` parameter is here so that the Platform_Owner oversight set is
    answered by this same function rather than by a second one, not so that rank can add
    anything. An organisation `admin` who is a plain member of a group therefore holds exactly
    what a plain member holds, which is nothing (R3.14, A9); the four `platform_owner` rows of
    `GROUP_ACTIONS` are the single exception to that, and they are not capabilities, so they are
    answered without consulting this set at all.

    The three roles, and why each answer is what it is:

    - `owner` holds all four, because R3.4 grants them and no grant row is needed to say so.
    - `administrator` holds exactly the recorded subset, intersected with `CAPABILITIES` so a
      value that predates a vocabulary change cannot confer anything (R3.6, R3.7).
    - `member` holds nothing. R3.5 writes a grant only alongside the `administrator` role and
      R3.17 empties the subset when demoting to `member`, so (member, non-empty grant) is a state
      the writes cannot produce; answering nothing for it means a half-applied demotion fails
      closed in both of its orders.
    """
    if not is_live_member(membership):
        return frozenset()
    role = membership.get("group_role")
    if role == "owner":
        return frozenset(CAPABILITIES)                                            # R3.4
    if role != "administrator":
        return frozenset()                                                        # R3.9
    recorded = membership.get("capabilities") or ()
    return frozenset(recorded) & frozenset(CAPABILITIES)                          # R3.6, R3.7


def _rank(user: dict | None) -> int:
    return ROLE_RANK.get((user or {}).get("role") or "", 0)


def _elapsed_s(message: dict, now: datetime | None) -> float | None:
    """Seconds since this message was posted, or None when the row cannot say.

    `created_at` comes from the database clock and arrives timezone-aware (R5.1). A row built by
    hand can be naive, and subtracting a naive datetime from an aware one raises `TypeError`
    rather than returning a wrong answer, so a naive value is read as UTC instead.

    **The two ends of this subtraction can come from two clocks**, and a caller that cares should
    pass `now` from the same one that wrote `created_at`. The default is the process clock, which
    is right for this deployment -- one host runs uvicorn and PostgreSQL together -- and wrong the
    moment the database is somewhere else. It is not a theoretical concern: the development
    database this was first exercised against runs a clock a year ahead of the host, which made
    every elapsed time negative and every author window look open. `edit_message` and
    `delete_message` run inside `tx()` and have the database clock to hand, so they pass it.
    """
    at = message.get("created_at")
    if at is None:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - at).total_seconds()


def _status_sentence(row: GroupAction, status: str) -> str:
    """The generic status refusal, for a status neither the row nor `STATUS_REFUSAL` answers.

    Only `active` can reach it today -- `STATUS_REFUSAL` carries `archived` and `deleted` -- and
    only for a row that excludes `active`, which is `unarchive` and `restore`, both of which
    carry their own `status_hint`. It exists so that a row added later without a hint refuses
    with a sentence rather than with a `KeyError`.
    """
    return (f"{row.label} is not available while this group is "
            f"{GROUP_STATUS_LABEL.get(status, status).lower()}.")


def _status_refusal(row: GroupAction, status: str, *, for_platform_owner: bool) -> Decision:
    """Step 4's answer: this group's own status refusing an action, in the status's own words.

    The row's `status_hint` wins where it has a sentence, because an action can deserve one of
    its own -- `unarchive` on an already-active group is not "archived", it is "already active".
    Where it has none, `STATUS_REFUSAL` answers, which is where R5.4's 409 for `archived` and
    R5.5's 404 for `deleted` live.

    The platform-owner branch is the exception the module docstring promised: 409 and never 404,
    so a Platform_Owner is told a deleted group is deleted rather than that it does not exist.
    """
    hint = row.status_hint.get(status)
    fallback = STATUS_REFUSAL.get(status)
    if for_platform_owner:
        if hint:
            return Decision(False, 409, hint)
        if status == "deleted":
            return Decision(False, 409, DELETED_FOR_PLATFORM_OWNER)              # R4.5, R4.7
        return Decision(False, 409, _status_sentence(row, status))
    if hint:
        # The sentence is the row's; the status code still comes from the group status, so
        # R5.4's 409 and R5.5's 404 cannot drift away from the text that explains them.
        return Decision(False, fallback.status if fallback else 409, hint)
    if fallback:
        return fallback
    return Decision(False, 409, _status_sentence(row, status))


def check_group_action(group: dict, membership: dict | None, user: dict, action: str,
                       *, target_user_id: int | None = None,
                       target_membership: dict | None = None,
                       message: dict | None = None, policy: Policy | None = None,
                       reason: str = "", live_member_count: int | None = None,
                       pin_count: int | None = None, now: datetime | None = None,
                       window_s: int | None = None) -> Decision:
    """Whether `user` may perform `action` in `group`. The single authorisation answer for chat.

    Three consumers, one function: a route raises `HTTPException(d.status, d.message)` from it, a
    renderer asks it through `available_group_actions` to decide which controls exist, and a test
    asserts on `(ok, status, message)` together -- so a refusal that is right for the wrong
    reason fails rather than passing.

    **The order of refusal is fixed**, because more than one criterion is true at once and only
    one message helps the person who tried:

      0. no acting user                                   -> 401, before anything is indexed
      0b. an action key absent from `GROUP_ACTIONS`       -> 400; a key not in the table is not
          an action, and a `KeyError` inside a renderer is a 500 for an authorisation question
       1. another organisation's group                    -> 404 `No such group.`      (R14.3)
       2. a `platform_owner` row, acting rank below 5     -> 403 naming `owner`        (R4.7)
       3. live membership, for every other action         -> 404 `No such group.`      (R3.18)
       4. the `min_rank` floor                            -> 403 naming the role       (R14.7)
       5. group status outside `row.statuses`             -> 409 or 404           (R5.4, R5.5)
       6. `owner_only` and not the Group_Owner            -> 403 naming the owner      (R3.8)
       7. ownership transfer while the flag is false      -> 403 naming the flag      (R3.11)
       8. the required capability is absent               -> 403 naming it             (R3.7)
       9. the action's own preconditions                  -> 400, 409

    Two placements in that list are decisions rather than transcription. The `min_rank` floor sits
    **after** the live-membership check, not with the other platform-rank question at step 2:
    every row declares floor 1 today and `auth.require_role("viewer")` already holds it (R14.7),
    but if a later row declares 2, a floor checked first would answer a low-rank stranger with
    403 and confirm that the group exists -- the leak Property 4 exists to catch. And membership
    is checked before status, so a non-member of an archived group is told `No such group.`
    rather than being told about a group they cannot see.

    **A precondition whose fact was not supplied is not checked.** `live_member_count`,
    `pin_count`, `target_membership` and `message` are facts a caller resolves; passing none of
    them asks the question `available_group_actions` needs -- "may this user add a member at
    all" rather than "may they add this one". The write is what must pass them, and each write in
    tasks 5 and 6 resolves them inside the transaction that holds the group row lock, which is
    the only place a count can be both current and still current when the row lands. The two
    counts are also held by the database, so an unpassed count costs a 409 that arrives from a
    constraint instead of a sentence. The one fact that refuses when it is missing is the live
    member count for `leave`, because there the unproven direction leaves a group with no owner.

    `now` and `window_s` are the two seams the author window needs and the only two parameters
    here that are not facts about the request: `now` is the clock the elapsed time is measured
    against, defaulting to this process's (see `_elapsed_s` for why a write passes the database's
    instead), and `window_s` overrides the configured window for this action, which is what lets
    the window be a generated input rather than an environment variable a test has to reassign.
    """
    if not user:
        return Decision(False, 401, "Sign in required.")
    row = GROUP_ACTIONS.get(action)
    if row is None:
        return Decision(False, 400, f"{action} is not a group action.")

    # 1. Tenant. Not "forbidden": a group in another organisation does not exist as far as this
    #    user is concerned, and saying otherwise confirms an identifier they should not be able
    #    to probe (R14.3, R14.4).
    if (group or {}).get("org_id") != user.get("org_id"):
        return Decision(False, 404, NO_SUCH_GROUP)

    # 2. The four platform-owner rows: rank `owner` and nothing else, and no live membership
    #    required -- oversight of a group the Platform_Owner is not in is the whole point (R4.6,
    #    R4.7). This is the single exception to "platform rank grants no group capability".
    if row.platform_owner:
        if _rank(user) < ROLE_RANK[PLATFORM_OWNER_ROLE]:
            return Decision(False, 403, f"{row.label} requires the platform role "
                                        f"{PLATFORM_OWNER_ROLE}, and yours is {user['role']}.")
    else:
        # 3. Live membership. An ended membership is history, and reads exactly like never
        #    having been added (R2.5, R3.18) -- the same sentence for every rank from 1 to 5.
        if not is_live_member(membership):
            return Decision(False, 404, NO_SUCH_GROUP)
        # 4. The platform rank floor this row declares (A8, R14.7).
        if _rank(user) < row.min_rank:
            needed = _ROLE_AT_RANK.get(row.min_rank, str(row.min_rank))
            return Decision(False, 403, f"{row.label} requires the platform role {needed} or "
                                        f"above, and yours is {user['role']}.")

    # 5. The group's own status, in its own words.
    status = (group or {}).get("status") or "active"
    if status not in row.statuses:
        return _status_refusal(row, status, for_platform_owner=row.platform_owner)

    caps = capabilities_of(group, membership, user)
    owner = is_group_owner(group, membership)

    # 6. Owner-reserved. R3.4 reserves these four to the Group_Owner and R3.8 requires the
    #    refusal to name them as the holder of that authority, so no grant can confer it.
    if row.owner_only and not owner:
        return Decision(False, 403, f"Only this group's owner can {row.label.lower()}. No "
                                    f"capability grant confers that, and a platform owner can "
                                    f"reassign the group if its owner is unreachable.")

    # 7. The organisation policy flag. Reached only by the Group_Owner, since step 6 has already
    #    refused everybody else, and skipped for a Platform_Owner because R3.11 refuses "a user
    #    whose Platform_Role is not `owner`" and A10 leaves the owner that one route while the
    #    flag is off. The Platform_Owner's own route is `reassign_owner` (R4.4).
    if action in POLICY_GATED_ACTIONS and _rank(user) < ROLE_RANK[PLATFORM_OWNER_ROLE]:
        if not (policy or STRICT_POLICY).ownership_transfer:
            return Decision(False, 403,
                            "Ownership transfer is switched off for this organisation "
                            "(chat_ownership_transfer_enabled). A platform owner can reassign "
                            "this group's owner instead.")

    # 8. The capability. The refusal names the capability itself and not only its label, because
    #    R3.7, R7.5 and R9.13 each require the name a grant screen shows (R3.3).
    if row.capability and row.capability not in caps:
        return Decision(False, 403, f"{row.label} needs the {row.capability} capability "
                                    f"({CAPABILITY_LABEL[row.capability].lower()}). This "
                                    f"group's owner can grant it.")

    # 9. The action's own preconditions.
    return _check_preconditions(group, user, row, caps=caps, owner=owner,
                                target_user_id=target_user_id,
                                target_membership=target_membership, message=message,
                                reason=reason, live_member_count=live_member_count,
                                pin_count=pin_count, now=now, window_s=window_s)


def _check_preconditions(group: dict, user: dict, row: GroupAction, *, caps: frozenset[str],
                         owner: bool, target_user_id: int | None,
                         target_membership: dict | None, message: dict | None, reason: str,
                         live_member_count: int | None, pin_count: int | None,
                         now: datetime | None, window_s: int | None) -> Decision:
    """Step 9 of `check_group_action`: what is left once the actor is allowed in principle.

    Split out because the eight questions above are one rule read in one order, and these are
    per-action facts; keeping them here means the order above stays readable as an order. Every
    branch returns a refusal or falls through, so there is exactly one `Decision(True)`.

    The acting membership arrives already reduced to the two things these branches ask about --
    `caps` and `owner` -- rather than as the row, so that there is no second place in the module
    where a capability or an ownership claim is derived.
    """
    action = row.key

    # A message named in a group it does not belong to is the same reachability question as the
    # group itself, and gets the same answer (R14.3, R9.2). Checked before anything reads the
    # message, so a probe for a message in another group learns nothing from the reply.
    if message is not None:
        gid, mgid = _group_id(group), message.get("group_id")
        elsewhere = (mgid is not None and gid is not None and mgid != gid)
        other_org = message.get("org_id") not in (None, user.get("org_id"))
        if elsewhere or other_org:
            return Decision(False, 404, NO_SUCH_GROUP)

    # The member named by an action that acts on one (R3.16, R4.4).
    if target_user_id is not None:
        if action == "remove_member" and target_user_id == user.get("id"):
            return Decision(False, 400, "Use Leave group to end your own membership of this "
                                        "group.")
        if action in SELF_TARGET_REFUSED and target_user_id == user.get("id"):
            return Decision(False, 400, f"{row.label} names you. Choose another live member of "
                                        f"this group.")
        if action in TARGET_LIVE_MEMBER_ACTIONS:
            # Refused rather than skipped when the membership was not resolved: naming a target
            # and not resolving it is a caller that forgot a read, and the honest answer to "is
            # this person a live member" with nothing to read is no. The group comparison is
            # what stops a membership of a *different* group answering for this one.
            live_here = (is_live_member(target_membership)
                         and target_membership.get("group_id") in (None, _group_id(group)))
            if not live_here:
                return Decision(False, 400, f"{row.label} needs a live member of this group. "
                                            f"Add them to the group first.")
            if action == "remove_member" and target_membership.get("group_role") == "owner":
                # R3.2: removing the owner would leave the group with none. The two ways
                # forward are the same two R2.9 names for the owner trying to leave.
                return Decision(False, 409,
                                "This group's owner cannot be removed. Transfer ownership to "
                                "another live member first, or ask a platform owner to reassign "
                                "the group.")

    # The 200-member cap (R2.7) and the 20-pin cap (R9.12). Both are refused again inside the
    # writing transaction under the group row lock, which is where two concurrent requests that
    # each saw 199 are told apart; this is the sentence the first of them reads.
    at_member_cap = live_member_count is not None and live_member_count >= MAX_LIVE_MEMBERS
    if action == "add_member" and at_member_cap:
        return Decision(False, 409, f"This group already holds {live_member_count} live "
                                    f"members, which is the {MAX_LIVE_MEMBERS}-member cap. "
                                    f"Remove a member before adding another.")
    if action == "pin" and pin_count is not None and pin_count >= MAX_PINS:
        return Decision(False, 409, f"This group already holds {pin_count} pinned messages, "
                                    f"which is the {MAX_PINS}-pin cap. Unpin one before "
                                    f"pinning another.")

    # Leaving. R2.8 grants a leave to a Group_Member and a Group_Administrator and names the
    # Group_Owner nowhere; R2.9 refuses the owner while another Live_Member remains; R3.2 forbids
    # any request that changes a membership from leaving the group with zero Group_Owners. Those
    # three together make the owner's leave a refusal in every case, which is why this branch
    # does not stop at R2.9's condition: a sole owner who left would leave a group whose
    # `owner_user_id` names somebody with no live membership, and Property 1 would be false.
    # The two cases get different sentences because R2.9's two ways forward -- transfer, and
    # Platform_Owner reassignment -- both need another live member, so neither is open to a sole
    # owner, and telling them to transfer would be advice they cannot take.
    if action == "leave" and owner:
        if live_member_count == 1:
            return Decision(False, 409,
                            "You own this group and you are its only live member, so leaving "
                            "would leave it with no owner. Delete the group, or add a member "
                            "and transfer ownership to them.")
        return Decision(False, 409,
                        "You own this group, so leaving it would leave it with no owner. "
                        "Transfer ownership to another live member, or ask a platform owner to "
                        "reassign the group.")

    # The moderation reason (R7.2). Held by `chat_messages_removal_reason` as well, so no other
    # writer can bypass it; this is the branch that produces the 400 with the sentence.
    if action in REASON_ACTIONS and len(reason.strip()) < MODERATION_REASON_MIN_CHARS:
        return Decision(False, 400, f"A removal needs a reason of at least "
                                    f"{MODERATION_REASON_MIN_CHARS} characters, because the "
                                    f"author is told why their message came down.")

    # The author window (R6.1, R6.2, R6.5, R6.7, R6.9, R6.10, A6). Skipped with no message,
    # which is the renderer asking whether this group permits author edits at all -- R3.9 says
    # every Live_Member may edit and delete their own, so the answer there is yes.
    if action in AUTHOR_WINDOWS and message is not None:
        window = AUTHOR_WINDOWS[action] if window_s is None else max(0, int(window_s))
        verb = _WINDOW_VERB[action]
        if message.get("author_id") != user.get("id"):
            # R6.7: somebody else's message is the moderation route, and the refusal names both
            # the author and the capability that would work.
            if "moderate_messages" not in caps:
                who = message.get("author_name") or "its author"
                return Decision(False, 403, f"Only {who} can {verb} this message. A holder of "
                                            f"the moderate_messages capability can edit or "
                                            f"remove it.")
            # A holder of `moderate_messages` is not window-bound: the content a moderator acts
            # on is usually older than any author window (A6, R3.3).
        elif window == 0:
            # Checked before the elapsed comparison, because `0 <= 0` would otherwise let an
            # edit through in the first second of a window that is meant to permit nothing
            # (R6.9, R6.10).
            return Decision(False, 409, WINDOW_DISABLED[action])
        else:
            elapsed = _elapsed_s(message, now)
            if elapsed is not None and elapsed > window:
                # "Whole minutes" is floor division rather than rounding, so the number names a
                # window the reader actually had rather than one they did not (R6.2).
                return Decision(False, 409,
                                f"You can only {verb} your own message within "
                                f"{window // 60} minutes of posting. A holder of the "
                                f"moderate_messages capability can still remove it.")

    return Decision(True)


def available_group_actions(group: dict, membership: dict | None, user: dict,
                            **ctx) -> list[GroupAction]:
    """The actions `user` may actually perform, for rendering controls (R3.15, R1.7).

    Derived by asking `check_group_action` for every key in `GROUP_ACTIONS`, never from a
    parallel rule set, so a control cannot appear for an action the handler refuses -- both
    answers come from the same lookup. The order is the table's declaration order, which is why
    `GROUP_ACTIONS` is a dict rather than a set.

    `ctx` passes straight through, so the renderer's two dozen questions cost no extra statement:
    a group view resolves the member count, the pin count and the policy once and asks about
    every control against them. An action that needs a reason is asked with a placeholder of the
    accepted length, the way `tasks.available_transitions` does it -- the control renders, the
    form collects the real reason and the write re-checks it.
    """
    out: list[GroupAction] = []
    for row in GROUP_ACTIONS.values():
        kw = dict(ctx)
        if row.key in REASON_ACTIONS:
            kw.setdefault("reason", _REASON_PLACEHOLDER)
        if check_group_action(group, membership, user, row.key, **kw).ok:
            out.append(row)
    return out


# ---------------- body masking: one rule, two languages (R6.6, R7.1, R7.6, R16.7) ----------

#: The only place a body is masked, and the SQL half of the pair. Every read that returns a body
#: selects through it; the `%s` is the boolean `may_read_removed` computes once per request.
#:
#: Three columns rather than one status, because the three are not the same thing: an author's
#: deletion empties `body` in the same statement that stamps `deleted_at` (R6.6 -- text no reader
#: may see is data with no reader), a moderation removal keeps the body for the three readers
#: R7.6 names, and a retention purge empties the body and every revision body (R16.7). The order
#: of the branches is the order of their authority: a purge outranks a removal, so a body the
#: retention horizon has taken is gone for the Platform_Owner too.
#:
#: **The `%s` sits in a SELECT expression**, so psycopg binds it before every parameter in the
#: WHERE clause -- psycopg binds `%s` in SQL *text* order, and getting the order wrong raises
#: nothing. Every caller in the read layer therefore assembles its parameter tuple as
#: (select, where, paging) segments rather than appending as the clauses are built. This exact
#: bug shipped once in `tasks.list_tasks`, where the overdue expression took `org_id`.
BODY_SQL = """
CASE WHEN m.purged_at  IS NOT NULL THEN NULL
     WHEN m.deleted_at IS NOT NULL THEN NULL
     WHEN m.removed_at IS NOT NULL AND NOT %s THEN NULL
     ELSE m.body END"""


def visible_body(message: dict, *, may_read_removed: bool) -> str | None:
    """The Python half of the pair: the body this reader may see, or None.

    Declared next to `BODY_SQL` the way `tasks.is_overdue` is declared next to
    `tasks.OVERDUE_SQL`, for the same reason -- the same rule in two languages is a real risk, so
    the two sit together and Property 7 asserts they agree on every generated input.

    None is not "no body": it is what the renderer turns into the placeholder each requirement
    asks for -- the author name and deletion timestamp (R6.6), the removal and its timestamp
    (R7.1), the retention marker (R16.7), or the reply-excerpt placeholder when the *referenced*
    message is gone (R9.5). The distinction between them is read from the three timestamps, which
    is why they survive the masking.

    Applying this to a row already selected through `BODY_SQL` is harmless and is the intended
    use: the masked value is None, and masking None again answers None.
    """
    if message.get("purged_at") is not None:
        return None                                                               # R16.7
    if message.get("deleted_at") is not None:
        return None                                                               # R6.6
    if message.get("removed_at") is not None and not may_read_removed:
        return None                                                               # R7.1
    return message.get("body")


def may_read_removed(group: dict, membership: dict | None, user: dict,
                     *, message: dict | None = None) -> bool:
    """R7.6: a body kept by a moderation removal is readable by the Group_Owner, the
    administrator who removed it and a Platform_Owner, whose read is audited under R4.2.

    Two calling modes, and the difference matters because one boolean is bound into `BODY_SQL`
    for a whole page of messages while R7.6's third reader is a property of one message:

    - **no `message`** -- the request-wide bind. True when this viewer could read *some* removed
      body in this group: the Group_Owner, a Platform_Owner, or a holder of `moderate_messages`,
      who is the only kind of user who can have been the remover. This is an upper bound on
      purpose, because a query that masked to NULL cannot be un-masked afterwards.
    - **with `message`** -- the exact answer for that message, which is what the renderer must
      apply through `visible_body`. A second administrator who holds `moderate_messages` but
      removed nothing is inside the bind and outside this answer, so the narrowing is what makes
      R7.6's "exactly" true, and Property 7 is the test that catches a renderer that skips it.

    A Platform_Owner is answered through platform rank, which is the one place in this module
    where rank confers a read, and it is the exception R3.14 names and R4.2 audits.
    """
    if _rank(user) >= ROLE_RANK[PLATFORM_OWNER_ROLE]:
        return True                                                               # R7.6, R4.2
    if is_group_owner(group, membership):
        return True                                                               # R7.6
    if message is not None:
        return message.get("removed_by") == user.get("id")                        # R7.6
    return "moderate_messages" in capabilities_of(group, membership, user)


# R12.8 and A12 are the same rule as the three above, one layer out, and are recorded here
# because this is where a reader looks for it: no category `chat` notification carries message
# text. The title and body of every chat notification are assembled from the group name, the
# author display name, a count and a link, so there is no code path that could put a body into
# `notifications.title` or `notifications.body` -- which is exactly what `notify._send_email`
# sends. `visible_body` is therefore never a notification input, and the notification writers in
# tasks 6 and 10 have no masked-body case to get right. Design §6 carries the dedupe keys.
