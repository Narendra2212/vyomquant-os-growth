"""The Product_Registry: one declarative Registry_Entry per product, validated at import.

This module is the single source of truth for Requirement 1. It sits on the read side of the
import graph and reaches exactly two app modules: ``actions`` (the Product_Action_Catalog, which
imports nothing from the app) and ``auth`` for ``ROLE_RANK``. ``auth`` reaches ``db``, which
imports ``psycopg`` and reads ``GROWTH_DB_URL`` at import but opens no connection -- so importing
this module performs no database connection and no socket operation (**R1.10**).

``validate_registry`` runs at import. An invalid registry therefore aborts startup before a
request is served, rather than rendering a half-built sidebar: a duplicate key would put two
entries on one route, and a missing ``default_probe_path`` would probe the wrong path and report
``endpoint_mismatch`` as though the product were misconfigured. Both are silent in the UI and
loud at import, which is the right trade for static data (**R1.8**, **R1.9**, **R9.8**,
**R13.3**).
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, NoReturn

from .actions import ACTION_KEYS, READ_KEYS
from .auth import ROLE_RANK

Tier = Literal["native", "linked", "declared"]
Group = Literal["Growth", "Content", "Revenue", "Products", "Operations", "Alternatives"]
Overlap = Literal["error_tracking", "orchestration", "analytics_bi", "messaging", "none"]
ProbeAuth = Literal["", "none", "bearer", "raw", "basic", "chatwoot", "n8n"]

GROUP_ORDER: tuple[Group, ...] = ("Growth", "Content", "Revenue", "Products", "Operations", "Alternatives")
TIERS: frozenset[str] = frozenset({"native", "linked", "declared"})
TIER_TEXT: dict[str, str] = {
    "native": "Built in",
    "linked": "Opens in product",
    "declared": "Planned",
}

#: The five permitted Overlap_Group values (**R1.7**, **R13.5**). Validation rule 4 checks
#: membership here; rule 10 checks the four non-``none`` memberships against the census.
OVERLAPS: frozenset[str] = frozenset(
    {"error_tracking", "orchestration", "analytics_bi", "messaging", "none"}
)

#: Placeholder that validate_registry rejects, so an unpinned version cannot reach production (R10.6).
UNPINNED = "UNPINNED"

# --------------------------------------------------------------------------------------------
# The nineteen-entry census, asserted by validation rules 9 and 10 when strict_census is set.
#
# These are Registry_Key sets, not product display names. The keys follow the convention the
# three worked entries in design.md establish -- the product name lowercased with every run of
# non-alphanumeric characters folded to a single underscore ("sentry", "listmonk", "posthog") --
# applied to the First_Batch and Backlog_Twelve rosters in requirements.md. Task 4.3 authors the
# entries against these two sets; changing a key here and in task 4.3 must happen together or
# rule 9 fires.
# --------------------------------------------------------------------------------------------

#: The eight First_Batch products, which carry Tier_Native or Tier_Linked (**R1.6**). Sentry
#: joined when the error_tracking overlap was settled: Growth OS reads and resolves its issues
#: in-page, which is Tier_Native however far away the product itself runs.
FIRST_BATCH: frozenset[str] = frozenset(
    {"postmill", "twenty", "chatwoot", "posthog", "listmonk", "mautic", "n8n", "sentry"}
)

#: The eleven Backlog_Twelve products, which carry Tier_Declared (**R1.6**). The name records
#: the roster requirements.md froze at twelve; Sentry left it for FIRST_BATCH and nothing took
#: its place, so the set holds eleven keys and the census below still holds nineteen entries.
BACKLOG_TWELVE: frozenset[str] = frozenset(
    {
        "activepieces",
        "analytics",
        "glitchtip",
        "metabase",
        "novu",
        "openenrich",
        "otel_collector",
        "postiz",
        "temporal",
        "uptime_kuma",
        "windmill",
    }
)

#: The four Overlap_Group memberships, recorded exactly (**R1.7**). A winner is now chosen in
#: all four: n8n for orchestration, PostHog for analytics_bi, listmonk for messaging, and
#: Sentry for error_tracking. Each loser keeps its entry and moves to the Alternatives
#: Sidebar_Group rather than being deleted, so the duplication stays on the record -- which is
#: why GlitchTip sits in Alternatives while Sentry stays in Operations: Sentry is no longer a
#: candidate but a working Tier_Native product that the founder reads errors in.
#:
#: Choosing a winner changes no membership here. The census records which products duplicate a
#: capability, not which of them won, and both error trackers are still vendored and still
#: Sentry-compatible. Erasing the group would delete the record that a choice was made; the
#: choice is recorded in the loser's backlog_reason instead (**R20.8**).
OVERLAP_MEMBERSHIPS: dict[str, frozenset[str]] = {
    "error_tracking": frozenset({"sentry", "glitchtip"}),
    "orchestration": frozenset({"n8n", "windmill", "activepieces", "temporal"}),
    "analytics_bi": frozenset({"posthog", "metabase", "analytics"}),
    "messaging": frozenset({"listmonk", "mautic", "novu", "postiz"}),
}

_CENSUS_SIZE = 19
_MAX_PURPOSE = 120
_MIN_BACKLOG_REASON = 20

_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
_ENV_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")

_TIER_RANK: dict[str, int] = {"native": 0, "linked": 1, "declared": 2}

#: Common fields every tier must populate (**R1.2**), checked by rule 3.
_COMMON_FIELDS = ("label", "version", "vendored_dir", "purpose")

#: Fields a Tier_Native entry must populate (**R1.3**), checked by rule 5.
_NATIVE_REQUIRED = (
    "base_env",
    "probe_path_env",
    "default_probe_path",
    "probe_auth",
    "route",
    "route_min_role",
)

#: Fields a Tier_Linked entry must populate (**R1.4**), checked by rule 6.
_LINKED_REQUIRED = (
    "base_env",
    "probe_path_env",
    "default_probe_path",
    "probe_auth",
    "handoff_path",
)

#: Fields a Tier_Linked entry must leave empty, because it has no Growth OS-rendered page.
_LINKED_FORBIDDEN = ("route", "read_actions", "write_actions")

#: Fields a Tier_Declared entry must leave empty (**R1.5**), checked by rule 8. A declared
#: product carries no link, no probe and no route, and records no Service_Account variable name.
_DECLARED_FORBIDDEN_SECRETS = ("probe_secret_envs", "action_secret_envs")
_DECLARED_FORBIDDEN = ("base_env", "route", "handoff_path", "probe_path_env")


class RegistryError(RuntimeError):
    """Raised at import of registry.py. Aborts startup before any request is served (R1.8, R1.9, R9.8, R13.3)."""

    def __init__(self, message: str, *, key: str = "", field: str = "") -> None:
        super().__init__(message)
        self.key = key
        self.field = field


@dataclass(frozen=True, slots=True)
class RegistryEntry:
    """One product, declared. Every field is static data; nothing here reads the environment."""

    # --- required for every tier (R1.2) ---
    key: str                       # ^[a-z][a-z0-9_]*$ ; used in URLs and cache keys
    label: str                     # display text, HTML-escaped at render
    group: Group
    tier: Tier
    overlap_group: Overlap
    version: str                   # pinned tag or commit sha; never UNPINNED
    vendored_dir: str              # directory name at the Repository root, or "external"
    purpose: str                   # <= 120 characters

    # --- required for native and linked (R1.3, R1.4) ---
    base_env: str = ""
    probe_path_env: str = ""
    default_probe_path: str = ""   # begins with exactly one "/"
    probe_auth: ProbeAuth = ""
    probe_secret_envs: tuple[str, ...] = ()    # credentials the probe needs; () only when probe_auth == "none"
    action_secret_envs: tuple[str, ...] = ()   # credentials the catalog actions need

    # --- required for native (R1.3) ---
    route: str = ""                # "/admin/products/<key>"
    route_min_role: str = ""       # rank must be >= rank("admin")
    read_actions: tuple[str, ...] = ()     # non-empty; each (key, name) in READ_KEYS
    write_actions: tuple[str, ...] = ()    # each (key, name) in ACTION_KEYS

    # --- required for linked (R1.4) ---
    handoff_path: str = ""         # path on the product's own origin, begins with "/"

    # --- required for declared (R1.5) ---
    # The recorded rationale for the deployment decision, >= 20 characters. Rule 8 requires it
    # of Tier_Declared only, so a probeable entry may carry one too: for a backlog product it
    # records why the product is not deployed, and for Sentry why its origin is external.
    backlog_reason: str = ""

    # --- cross-tier metadata ---
    can_message_people: bool = False   # drives the R9.6 caution and the R7.7 catalog restriction
    memory_note: str = ""              # R11.4, for the five heavy products
    upstream: str = ""                 # R10.7, how to re-obtain the tree

    @property
    def tier_text(self) -> str:
        return TIER_TEXT[self.tier]

    @property
    def sidebar_min_role(self) -> str:
        """Native entries use their recorded route role; linked and declared are admin-only."""
        return self.route_min_role if self.tier == "native" else "admin"

    @property
    def sort_key(self) -> tuple[int, int, int, str, str]:
        tier_rank = _TIER_RANK[self.tier]
        return (1, 0, tier_rank, self.label.casefold(), self.key)


def _fail(key: str, field: str, reason: str) -> NoReturn:
    """Raise a RegistryError naming the Registry_Key and the field at fault (R1.9, R13.3)."""
    raise RegistryError(
        f"registry: entry {key!r} field {field!r} {reason}", key=key, field=field
    )


def _single_leading_slash(path: str) -> bool:
    """True when the path begins with exactly one '/'."""
    return path.startswith("/") and not path.startswith("//")


def validate_registry(
    entries: Sequence[RegistryEntry],
    *,
    action_keys: frozenset[tuple[str, str]] = ACTION_KEYS,
    read_keys: frozenset[tuple[str, str]] = READ_KEYS,
    strict_census: bool = True,
) -> tuple[RegistryEntry, ...]:
    """Validate and return the entries in canonical sort order.

    Raises RegistryError on the first violation. Every message contains the offending
    Registry_Key and, where a field is at fault, the field name (R1.9, R13.3).
    `strict_census=False` lets property tests validate arbitrary generated lists without
    asserting the nineteen-entry census of R1.1/R1.6/R1.7.

    The ten rules are applied rule-major: rule 1 over every entry, then rule 2 over the whole
    list, then rule 3 over every entry, and so on. Rules 2, 9 and 10 are inherently whole-list
    rules, so no other ordering is available to them, and the design's table is read as the
    order the *rules* run in rather than the order the entries do.
    """
    entries = tuple(entries)

    # --- Rule 1: key pattern (R1.2) -------------------------------------------------------
    for entry in entries:
        if not _KEY_PATTERN.match(entry.key):
            _fail(
                entry.key,
                "key",
                f"is not a valid Registry_Key: it must match {_KEY_PATTERN.pattern}",
            )

    # --- Rule 2: keys are distinct (R1.8) -------------------------------------------------
    first_seen: dict[str, int] = {}
    for position, entry in enumerate(entries):
        if entry.key in first_seen:
            raise RegistryError(
                f"registry: duplicate Registry_Key '{entry.key}' at positions "
                f"{first_seen[entry.key]} and {position}",
                key=entry.key,
                field="key",
            )
        first_seen[entry.key] = position

    # --- Rule 3: common fields, purpose length, pinned version (R1.2, R10.6) --------------
    for entry in entries:
        for field in _COMMON_FIELDS:
            if not getattr(entry, field):
                _fail(entry.key, field, "is required for every tier and is empty")
        if len(entry.purpose) > _MAX_PURPOSE:
            _fail(
                entry.key,
                "purpose",
                f"is {len(entry.purpose)} characters, over the "
                f"{_MAX_PURPOSE}-character limit",
            )
        if entry.version == UNPINNED:
            _fail(
                entry.key,
                "version",
                f"is the {UNPINNED} placeholder: the pinned version must be resolved from the "
                f"vendored tree before the entry can ship",
            )

    # --- Rule 4: group, tier and overlap membership (R1.2, R13.5) -------------------------
    for entry in entries:
        if entry.group not in GROUP_ORDER:
            _fail(
                entry.key,
                "group",
                f"is {entry.group!r}, which is not one of the six Sidebar_Group values "
                f"{list(GROUP_ORDER)}",
            )
        if entry.tier not in TIERS:
            _fail(
                entry.key,
                "tier",
                f"is {entry.tier!r}, which is not one of the three Integration_Tier values "
                f"{sorted(TIERS)}",
            )
        if entry.overlap_group not in OVERLAPS:
            _fail(
                entry.key,
                "overlap_group",
                f"is {entry.overlap_group!r}, which is not one of the five Overlap_Group "
                f"values {sorted(OVERLAPS)}",
            )

    # --- Rule 5: the Tier_Native field set (R1.3, R3.3, R6.2) -----------------------------
    for entry in entries:
        if entry.tier != "native":
            continue
        for field in _NATIVE_REQUIRED:
            if not getattr(entry, field):
                _fail(entry.key, field, "is required for Tier_Native and is empty")
        if not _single_leading_slash(entry.default_probe_path):
            _fail(
                entry.key,
                "default_probe_path",
                f"is {entry.default_probe_path!r}, which must begin with exactly one '/'",
            )
        expected_route = f"/admin/products/{entry.key}"
        if entry.route != expected_route:
            _fail(
                entry.key,
                "route",
                f"is {entry.route!r}, but a Tier_Native route is always "
                f"{expected_route!r}",
            )
        if entry.route_min_role not in ROLE_RANK:
            _fail(
                entry.key,
                "route_min_role",
                f"is {entry.route_min_role!r}, which is not one of the Role_Rank roles "
                f"{sorted(ROLE_RANK)}",
            )
        if ROLE_RANK[entry.route_min_role] < ROLE_RANK["admin"]:
            _fail(
                entry.key,
                "route_min_role",
                f"is {entry.route_min_role!r}, which ranks below 'admin': a product route "
                f"carries an 'admin' decorator floor plus an in-handler exact check, so a "
                f"lower recorded role could never be reached",
            )
        if not entry.read_actions:
            _fail(
                entry.key,
                "read_actions",
                "is empty: Tier_Native requires at least one read action so the product page "
                "has something to render",
            )
        for action in entry.read_actions:
            if (entry.key, action) not in read_keys:
                _fail(
                    entry.key,
                    "read_actions",
                    f"names {action!r}, which is not a GET action in the "
                    f"Product_Action_Catalog",
                )
        for action in entry.write_actions:
            if (entry.key, action) not in action_keys:
                _fail(
                    entry.key,
                    "write_actions",
                    f"names {action!r}, which is absent from the Product_Action_Catalog",
                )

    # --- Rule 6: the Tier_Linked field set (R1.4) -----------------------------------------
    for entry in entries:
        if entry.tier != "linked":
            continue
        for field in _LINKED_REQUIRED:
            if not getattr(entry, field):
                _fail(entry.key, field, "is required for Tier_Linked and is empty")
        for field in ("default_probe_path", "handoff_path"):
            value = getattr(entry, field)
            if not _single_leading_slash(value):
                _fail(
                    entry.key,
                    field,
                    f"is {value!r}, which must begin with exactly one '/'",
                )
        for field in _LINKED_FORBIDDEN:
            if getattr(entry, field):
                _fail(
                    entry.key,
                    field,
                    "must be empty on a Tier_Linked entry: Growth OS hands off to the "
                    "product's own UI rather than rendering its data",
                )

    # --- Rule 7: the probe-credential split (R1.3, R1.4, R4.4) ----------------------------
    # probe_secret_envs may be empty exactly when the entry declares that its probe sends no
    # credential. The empty branch is gated on the entry's own probe_auth, so it cannot widen
    # quietly. See the resolution of Open Question 2: PostHog's /api/health is genuinely
    # unauthenticated, and fabricating a probe credential would make R4.4 report
    # not_configured for a reachable product.
    for entry in entries:
        if entry.tier not in ("native", "linked"):
            continue
        if not entry.probe_secret_envs and entry.probe_auth != "none":
            _fail(
                entry.key,
                "probe_secret_envs",
                f"is empty while probe_auth is {entry.probe_auth!r}: only "
                f"probe_auth == 'none' records a probe that sends no credential",
            )
        for field in ("probe_secret_envs", "action_secret_envs"):
            for name in getattr(entry, field):
                if not _ENV_PATTERN.match(name):
                    _fail(
                        entry.key,
                        field,
                        f"records environment variable name {name!r}, which must match "
                        f"{_ENV_PATTERN.pattern}",
                    )

    # --- Rule 8: the Tier_Declared field set (R1.5) ---------------------------------------
    for entry in entries:
        if entry.tier != "declared":
            continue
        if len(entry.backlog_reason) < _MIN_BACKLOG_REASON:
            _fail(
                entry.key,
                "backlog_reason",
                f"is {len(entry.backlog_reason)} characters: Tier_Declared requires at least "
                f"{_MIN_BACKLOG_REASON}",
            )
        for field in _DECLARED_FORBIDDEN_SECRETS:
            if getattr(entry, field) != ():
                _fail(
                    entry.key,
                    field,
                    "must be empty on a Tier_Declared entry: a declared product records no "
                    "Service_Account environment variable name",
                )
        for field in _DECLARED_FORBIDDEN:
            if getattr(entry, field):
                _fail(
                    entry.key,
                    field,
                    "must be empty on a Tier_Declared entry: a declared product carries no "
                    "link, no probe and no route",
                )

    if strict_census:
        by_key = {entry.key: entry for entry in entries}

        # --- Rule 9: the nineteen-entry census (R1.1, R1.6) -------------------------------
        if len(entries) != _CENSUS_SIZE:
            raise RegistryError(
                f"registry: the Product_Registry holds {len(entries)} entries, expected "
                f"exactly {_CENSUS_SIZE}: one per vendored tree plus Chatwoot"
            )
        probeable_keys = {e.key for e in entries if e.tier != "declared"}
        declared_keys = {e.key for e in entries if e.tier == "declared"}
        for key in sorted(probeable_keys - FIRST_BATCH):
            _fail(
                key,
                "tier",
                f"is {by_key[key].tier!r}, but only the eight First_Batch products carry "
                f"Tier_Native or Tier_Linked",
            )
        for key in sorted(FIRST_BATCH - probeable_keys):
            _fail(
                key,
                "tier",
                "is missing: every First_Batch product must carry Tier_Native or Tier_Linked",
            )
        for key in sorted(declared_keys - BACKLOG_TWELVE):
            _fail(
                key,
                "tier",
                "is 'declared', but only the eleven Backlog_Twelve products carry "
                "Tier_Declared",
            )
        for key in sorted(BACKLOG_TWELVE - declared_keys):
            _fail(
                key,
                "tier",
                "is missing: every Backlog_Twelve product must carry Tier_Declared",
            )

        # --- Rule 10: the four overlap memberships (R1.7) ---------------------------------
        for overlap, expected_keys in OVERLAP_MEMBERSHIPS.items():
            actual_keys = {e.key for e in entries if e.overlap_group == overlap}
            for key in sorted(actual_keys - expected_keys):
                _fail(
                    key,
                    "overlap_group",
                    f"is {overlap!r}, but that overlap group is exactly "
                    f"{sorted(expected_keys)}",
                )
            for key in sorted(expected_keys - actual_keys):
                _fail(
                    key,
                    "overlap_group",
                    f"must be {overlap!r}: that overlap group is exactly "
                    f"{sorted(expected_keys)}",
                )
        overlapping = frozenset().union(*OVERLAP_MEMBERSHIPS.values())
        for entry in entries:
            if entry.key not in overlapping and entry.overlap_group != "none":
                _fail(
                    entry.key,
                    "overlap_group",
                    f"is {entry.overlap_group!r}, but the product duplicates no other "
                    f"product's capability and must record 'none'",
                )

    return tuple(sorted(entries, key=lambda e: e.sort_key))


# --------------------------------------------------------------------------------------------
# Task 4.3 authors the nineteen Registry_Entry literals into _ENTRIES below, with each version
# copied verbatim from docs/pinned-versions.md.
#
# The tuple is empty until then, and deliberately so: nine of the nineteen pinned versions are
# still unresolved, validation rule 3 rejects UNPINNED (**R10.6**), and inventing a version to
# fill the gap is exactly what R10.6 exists to prevent. An empty tuple keeps the module
# importable, so the types, the constants, validate_registry and the lookup helpers are all
# usable now -- by the property test in task 4.1 and by safe.py in task 6.1 -- while nothing
# fabricated reaches the registry.
#
# Rules 9 and 10 are the nineteen-entry census, and they stay armed: _STRICT_CENSUS is True the
# moment _ENTRIES holds anything at all, so task 4.3 cannot land a partial or miscounted
# registry. The census is skipped only for the empty tuple, which is the pre-4.3 state.
# --------------------------------------------------------------------------------------------
_ENTRIES: tuple[RegistryEntry, ...] = (
    # ---------------- First_Batch: Tier_Native (7) ----------------
    RegistryEntry(
        key="postmill", label="Postmill", group="Content", tier="native", overlap_group="none",
        version="1.3.0", vendored_dir="postmill-app-main",
        purpose="Social publishing and channel analytics across many channels.",
        base_env="POSTMILL_BASE_URL", probe_path_env="POSTMILL_PROBE_PATH",
        default_probe_path="/public/v1/integrations", probe_auth="raw",
        probe_secret_envs=("POSTMILL_API_KEY",), action_secret_envs=("POSTMILL_API_KEY",),
        route="/admin/products/postmill", route_min_role="admin",
        read_actions=("list_posts",), write_actions=("create_post_draft",),
        can_message_people=True, upstream="https://github.com/postmill-ai/postmill-app",
    ),
    RegistryEntry(
        key="twenty", label="Twenty CRM", group="Revenue", tier="native", overlap_group="none",
        version="0.2.1", vendored_dir="twenty-main",
        purpose="CRM records for creators, partners and prospects.",
        base_env="TWENTY_BASE_URL", probe_path_env="TWENTY_PROBE_PATH",
        default_probe_path="/rest/people?limit=1", probe_auth="bearer",
        probe_secret_envs=("TWENTY_API_KEY",), action_secret_envs=("TWENTY_API_KEY",),
        route="/admin/products/twenty", route_min_role="admin",
        read_actions=("list_people", "list_companies"), write_actions=("create_person",),
        upstream="https://github.com/twentyhq/twenty",
    ),
    RegistryEntry(
        # Hosted externally, so vendored_dir is external and no tree is expected here.
        # The version is nonetheless read from real source: vq-growth/chatwoot-develop
        # holds Chatwoot 4.19.1. That directory is git-ignored for size, not discarded.
        key="chatwoot", label="Chatwoot", group="Operations", tier="native", overlap_group="none",
        version="v4.19.1", vendored_dir="external",
        purpose="Support inboxes and conversations.",
        base_env="CHATWOOT_BASE_URL", probe_path_env="CHATWOOT_PROBE_PATH",
        default_probe_path="/api/v1/profile", probe_auth="chatwoot",
        probe_secret_envs=("CHATWOOT_API_TOKEN",),
        action_secret_envs=("CHATWOOT_API_TOKEN", "CHATWOOT_ACCOUNT_ID"),
        route="/admin/products/chatwoot", route_min_role="admin",
        read_actions=("list_conversations", "list_inboxes"),
        upstream="https://github.com/chatwoot/chatwoot",
    ),
    RegistryEntry(
        key="listmonk", label="listmonk", group="Growth", tier="native", overlap_group="messaging",
        version="v7.0.0-beta.1", vendored_dir="listmonk-master",
        purpose="Newsletter lists, subscribers and campaign records.",
        base_env="LISTMONK_BASE_URL", probe_path_env="LISTMONK_PROBE_PATH",
        default_probe_path="/api/lists?per_page=1", probe_auth="basic",
        probe_secret_envs=("LISTMONK_USERNAME", "LISTMONK_PASSWORD"),
        action_secret_envs=("LISTMONK_USERNAME", "LISTMONK_PASSWORD"),
        route="/admin/products/listmonk", route_min_role="admin",
        read_actions=("list_subscribers", "list_campaigns"),
        write_actions=("create_subscriber",),
        can_message_people=True, upstream="https://github.com/knadh/listmonk",
    ),
    RegistryEntry(
        key="mautic", label="Mautic", group="Growth", tier="native", overlap_group="messaging",
        version="7.2.2", vendored_dir="mautic-7.x",
        purpose="Lifecycle automation and contact records.",
        base_env="MAUTIC_BASE_URL", probe_path_env="MAUTIC_PROBE_PATH",
        default_probe_path="/api/contacts?limit=1", probe_auth="bearer",
        probe_secret_envs=("MAUTIC_API_TOKEN",),
        # Mautic installs use either a bearer token or Basic auth; _configured reads both paths,
        # so both credential sets are declared and therefore both get redacted and documented.
        action_secret_envs=("MAUTIC_API_TOKEN", "MAUTIC_USERNAME", "MAUTIC_PASSWORD"),
        route="/admin/products/mautic", route_min_role="admin",
        read_actions=("list_contacts",), write_actions=("create_contact",),
        can_message_people=True, upstream="https://github.com/mautic/mautic",
    ),
    RegistryEntry(
        key="n8n", label="n8n", group="Operations", tier="native", overlap_group="orchestration",
        version="2.44.7", vendored_dir="external",
        purpose="Workflow orchestration. The root n8n directory holds generated workflows only.",
        base_env="N8N_BASE_URL", probe_path_env="N8N_PROBE_PATH",
        default_probe_path="/api/v1/workflows?limit=1", probe_auth="n8n",
        probe_secret_envs=("N8N_API_KEY",), action_secret_envs=("N8N_API_KEY",),
        route="/admin/products/n8n", route_min_role="admin",
        read_actions=("list_workflows", "list_executions"),
        upstream="https://github.com/n8n-io/n8n",
    ),
    RegistryEntry(
        # External origin, like Chatwoot and n8n above. The tier records how deeply Growth OS
        # integrates a product, not where it runs, and `linked` could not carry this one:
        # _LINKED_FORBIDDEN empties route, read_actions and write_actions, which are exactly
        # the fields the issue page and the resolve action need (R20.4, R20.5).
        #
        # vendored_dir stays "sentry-master" because it names the tree the pinned version was
        # read from, which scripts/capture_pinned_versions.py and docs/pinned-versions.md both
        # still do, not the place the product runs.
        #
        # SENTRY_ORG_SLUG is read by the action path but deliberately absent from
        # action_secret_envs: safe._secret_values() redacts every declared credential value of
        # six characters or more from every log record, and an org slug is a readable word, so
        # declaring it would redact the company name from log lines across the application. It
        # is documented through sync_env_example.py's EXTRAS instead.
        key="sentry", label="Sentry", group="Operations", tier="native",
        overlap_group="error_tracking", version="26.10.0", vendored_dir="sentry-master",
        purpose="Application error and performance monitoring for both systems.",
        base_env="SENTRY_BASE_URL", probe_path_env="SENTRY_PROBE_PATH",
        # Lists the projects the token can see and needs no org slug, so the probe works before
        # the org is configured and reports auth_error distinctly from endpoint_mismatch.
        default_probe_path="/api/0/projects/", probe_auth="bearer",
        probe_secret_envs=("SENTRY_AUTH_TOKEN",), action_secret_envs=("SENTRY_AUTH_TOKEN",),
        route="/admin/products/sentry", route_min_role="admin",
        read_actions=("list_issues",), write_actions=("resolve_issue",),
        backlog_reason=(
            "Origin is external: self-hosting needs 4 cores and 16 GiB against this host's "
            "2 cores and 1.9 GiB, so Sentry runs elsewhere and adds no container here."
        ),
        memory_note="Heavy: never co-locate on the Growth OS host. See README.",
        upstream="https://github.com/getsentry/sentry",
    ),
    # ---------------- First_Batch: Tier_Linked (1) ----------------
    RegistryEntry(
        key="posthog", label="PostHog", group="Products", tier="linked", overlap_group="analytics_bi",
        version="untagged-selfhost", vendored_dir="posthog-master",
        purpose="Product analytics: events, funnels and retention.",
        base_env="POSTHOG_BASE_URL", probe_path_env="POSTHOG_PROBE_PATH",
        default_probe_path="/api/health", probe_auth="none",
        probe_secret_envs=(), action_secret_envs=("POSTHOG_PROJECT_KEY",),
        handoff_path="/",
        memory_note="Heavy: needs a separately sized host. See README.",
        upstream="https://github.com/PostHog/posthog",
    ),
    # ---------------- Backlog_Twelve: Tier_Declared (11) ----------------
    RegistryEntry(
        key="glitchtip", label="GlitchTip", group="Alternatives", tier="declared", overlap_group="error_tracking",
        version="6.2", vendored_dir="glitchtip-master",
        purpose="Sentry-compatible error tracking with a lighter footprint.",
        backlog_reason="Withdrawn in favour of Sentry, which is the integrated error tracker; kept as an alternative.",
        upstream="https://gitlab.com/glitchtip/glitchtip",
    ),
    RegistryEntry(
        key="windmill", label="Windmill", group="Alternatives", tier="declared", overlap_group="orchestration",
        version="1.850.0", vendored_dir="windmill-main",
        purpose="Script and flow orchestration with a developer-first model.",
        backlog_reason="n8n is the chosen orchestrator and drives the live workflows; kept as an alternative.",
        memory_note="Heavy: needs a separately sized host. See README.",
        upstream="https://github.com/windmill-labs/windmill",
    ),
    RegistryEntry(
        key="activepieces", label="Activepieces", group="Alternatives", tier="declared", overlap_group="orchestration",
        version="0.93.0", vendored_dir="activepieces-main",
        purpose="No-code automation flows with a large connector library.",
        backlog_reason="n8n is the chosen orchestrator and drives the live workflows; kept as an alternative.",
        upstream="https://github.com/activepieces/activepieces",
    ),
    RegistryEntry(
        key="temporal", label="Temporal", group="Alternatives", tier="declared", overlap_group="orchestration",
        version="v1.31", vendored_dir="temporal-main",
        purpose="Durable execution for long-running workflows.",
        backlog_reason="n8n is the chosen orchestrator and drives the live workflows; kept as an alternative.",
        memory_note="Heavy: needs a separately sized host. See README.",
        upstream="https://github.com/temporalio/temporal",
    ),
    RegistryEntry(
        key="metabase", label="Metabase", group="Alternatives", tier="declared", overlap_group="analytics_bi",
        version="v0.64.2", vendored_dir="metabase-master",
        purpose="Business intelligence dashboards over the Growth OS database.",
        backlog_reason="PostHog is the chosen analytics product and is connected; kept as an alternative.",
        memory_note="Heavy: needs a separately sized host. See README.",
        upstream="https://github.com/metabase/metabase",
    ),
    RegistryEntry(
        key="analytics", label="Plausible analytics", group="Alternatives", tier="declared", overlap_group="analytics_bi",
        version="v3.2.0", vendored_dir="analytics-master",
        purpose="Privacy-friendly website analytics.",
        backlog_reason="PostHog is the chosen analytics product and is connected; kept as an alternative.",
        upstream="https://github.com/plausible/analytics",
    ),
    RegistryEntry(
        key="novu", label="Novu", group="Alternatives", tier="declared", overlap_group="messaging",
        version="v2.2.0", vendored_dir="novu-next",
        purpose="Multi-channel notification infrastructure.",
        backlog_reason="listmonk is the chosen messaging product and is connected; kept as an alternative.",
        upstream="https://github.com/novuhq/novu",
    ),
    RegistryEntry(
        key="postiz", label="Postiz", group="Alternatives", tier="declared", overlap_group="messaging",
        version="1.0.0", vendored_dir="postiz-app-main",
        purpose="Social post scheduling across many channels.",
        backlog_reason="Postmill is the chosen social publisher and listmonk owns messaging; kept as one.",
        upstream="https://github.com/gitroomhq/postiz-app",
    ),
    RegistryEntry(
        key="openenrich", label="OpenEnrich", group="Growth", tier="declared", overlap_group="none",
        version="0.1.0", vendored_dir="openenrich-main",
        purpose="Contact and company enrichment for creator discovery.",
        backlog_reason="Not yet needed: creator discovery runs on first-party scoring today.",
        upstream="https://github.com/openenrich/openenrich",
    ),
    RegistryEntry(
        key="otel_collector", label="OpenTelemetry Collector", group="Operations", tier="declared", overlap_group="none",
        version="v1.70.0", vendored_dir="opentelemetry-collector-main",
        purpose="Telemetry pipeline for traces, metrics and logs.",
        backlog_reason="Sentry is the chosen error tracker and ingests directly, so no collector is needed yet.",
        upstream="https://github.com/open-telemetry/opentelemetry-collector",
    ),
    RegistryEntry(
        key="uptime_kuma", label="Uptime Kuma", group="Operations", tier="declared", overlap_group="none",
        version="3.0.0-beta.0", vendored_dir="uptime-kuma-master",
        purpose="Uptime and certificate monitoring with alerting.",
        backlog_reason="Deferred: readiness probes cover the connector surface for now.",
        upstream="https://github.com/louislam/uptime-kuma",
    ),
)

_STRICT_CENSUS: bool = bool(_ENTRIES)

REGISTRY: tuple[RegistryEntry, ...] = validate_registry(
    _ENTRIES, strict_census=_STRICT_CENSUS
)
BY_KEY: dict[str, RegistryEntry] = {e.key: e for e in REGISTRY}
PROBEABLE: tuple[RegistryEntry, ...] = tuple(
    e for e in REGISTRY if e.tier in ("native", "linked")
)


def get(key: str) -> RegistryEntry | None:
    """The entry for a Registry_Key, or None when the key is not registered."""
    return BY_KEY.get(key)


def declared_env_names() -> frozenset[str]:
    """Every environment variable name the registry declares, for safe.py and .env.example."""
    names: set[str] = set()
    for entry in REGISTRY:
        if entry.base_env:
            names.add(entry.base_env)
        if entry.probe_path_env:
            names.add(entry.probe_path_env)
        names.update(entry.probe_secret_envs)
        names.update(entry.action_secret_envs)
    return frozenset(names)


def secret_env_names() -> frozenset[str]:
    """Every credential variable name, probe-side and action-side, across the registry."""
    names: set[str] = set()
    for entry in REGISTRY:
        names.update(entry.probe_secret_envs)
        names.update(entry.action_secret_envs)
    return frozenset(names)
