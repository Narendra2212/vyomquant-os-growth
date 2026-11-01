# Design Document: Unified Platform Integration

## Overview

Growth OS becomes the single front door to nineteen products by adding one declarative registry and
four thin layers that read it. Nothing merges. No product UI is proxied. No product source is compiled
into `growth_api/`. `docker-compose.yml` keeps exactly the five services it has today.

The whole feature is five new modules, five changed modules, one `.gitignore`, one `README.md`, and
**no database migration**.

### New modules

| Module | Role | Imports from the app |
| --- | --- | --- |
| `growth_api/app/actions.py` | The `_ACTIONS` catalog, moved out of `integrations.py` so the registry can validate against it without a cycle | nothing |
| `growth_api/app/registry.py` | `RegistryEntry`, the nineteen literals, `validate_registry`, `RegistryError` | `actions`, `auth` (for `ROLE_RANK`) |
| `growth_api/app/nav.py` | First-party page records and the sidebar derivation pipeline | `registry`, `readiness`, `db` |
| `growth_api/app/readiness.py` | `Readiness`, the in-process cache, the probe orchestration, the readiness page and endpoints | `registry`, `integrations`, `safe`, `auth` |
| `growth_api/app/products.py` | `/admin/products/{key}` and `/go/{key}` | `registry`, `readiness`, `integrations`, `safe` |
| `growth_api/app/safe.py` | `safe_detail`, `safe_http_exception`, `RedactingFilter` | `registry` |

### Changed modules

| Module | Change |
| --- | --- |
| `ui.py` | `NAV` deleted. `admin_page` keeps its signature and gains a left-sidebar shell built by `nav.build_nav`. `STYLE` gains the sidebar rules. `RANK` becomes an alias of `auth.ROLE_RANK`. |
| `integrations.py` | `CONNECTORS` derived from `REGISTRY`. `_ACTIONS` imported from `actions.py`. `status="error"` → `status="probe_error"`. Detail strings routed through `safe.py`. Read-only-action-with-payload returns 422 instead of 405. An injectable `_build_opener` seam for test transports. |
| `auth.py` | One added line in `require_role`'s dependency: set a `REQUEST_CTX` contextvar holding the request path and the nav cookie. |
| `main.py` | Include `readiness.router` and `products.router`. Install `RedactingFilter` in `lifespan`. Add a missing-draft 404 guard in `decide`. |
| `common.py` | Unchanged logic. `save_draft` is not touched. (Listed so the chokepoint claim is explicit: this feature adds no caller that bypasses it.) |

### Import graph

```
actions ──┐
          ├─> registry ──> nav ──> ui ──> dashboard / studio / launch / team / affiliates / main
auth ─────┘        │        │       │
 │                 │        │       └─> products, readiness
 └─> db            └──> safe┘
```

Acyclic. `registry.py` reaches `auth.ROLE_RANK`, and `auth.py` reaches `db.py`, which imports `psycopg`
and reads `GROWTH_DB_URL` at import but opens no connection — so importing the registry performs no
database connection and no socket operation, satisfying **R1.10**.

### What "accessible through the dashboard and sidebar" means concretely

| Tier | Count | Sidebar entry | What a click does |
| --- | --- | --- | --- |
| `Tier_Native` | 6 — Postmill, Twenty, Chatwoot, listmonk, Mautic, n8n | links to `/admin/products/<key>`, marker `Built in` | Growth OS page rendering that product's registered read actions in the Growth OS layout |
| `Tier_Linked` | 1 — PostHog | links to `/admin/products/posthog`, marker `Opens in product` | Growth OS page showing readiness, the governance caution, and a hand-off button to `/go/posthog` |
| `Tier_Declared` | 12 — the Backlog_Twelve | plain text, marker `Planned` | nothing; both product routes return 404 |

The six/one split is derived, not chosen by taste: `Tier_Native` requires at least one **read** action in
the Product_Action_Catalog so **R6.1** has something to render. PostHog's only catalog action is
`capture_event`, a write, so PostHog is `Tier_Linked`. Every other First_Batch product has a `list_*`
action today.

---

## Architecture

### Component diagram

```mermaid
graph TD
    subgraph env["Process environment (the only secret source)"]
        E1["*_BASE_URL"]
        E2["*_API_KEY / *_TOKEN / *_PASSWORD"]
        E3["*_PROBE_PATH"]
    end

    subgraph leaf["Leaf layer - no DB, no network at import"]
        ACT["actions.py<br/>ACTIONS, ACTION_KEYS<br/>READ_ACTIONS / WRITE_ACTIONS"]
        REG["registry.py<br/>REGISTRY: 19 frozen entries<br/>validate_registry at import"]
    end

    subgraph read["Read paths"]
        NAV["nav.py<br/>build_nav(role, path, active)<br/>cache-only, zero HTTP"]
        RDY["readiness.py<br/>ReadinessCache + Readiness_Prober<br/>60s Staleness_Bound"]
    end

    subgraph write["Write path - unchanged chokepoint"]
        RUN["integrations.run_integration_action<br/>Action_Runner"]
        SD["common.save_draft<br/>Draft_Chokepoint"]
        CG["compliance.check<br/>Compliance_Gate"]
    end

    subgraph render["Render layer"]
        UIP["ui.admin_page(title, body, active, pending)"]
        PRD["products.py<br/>/admin/products/{key}, /go/{key}"]
        RPG["integrations.py<br/>/admin/integrations readiness page"]
    end

    SAFE["safe.py<br/>safe_detail + RedactingFilter"]
    AUD["auth.audit -> audit_log"]
    LOG["logging: growth.readiness / growth.actions"]

    ACT --> REG
    REG --> NAV
    REG --> RDY
    REG --> RUN
    REG --> PRD
    REG --> SAFE
    ACT --> RUN

    E1 --> RDY
    E2 --> RDY
    E3 --> RDY
    E1 --> RUN
    E2 --> RUN

    RDY -. "cache read only" .-> NAV
    NAV --> UIP
    RDY --> RPG
    RDY --> PRD
    RUN --> PRD

    SAFE --> RPG
    SAFE --> PRD
    SAFE --> RUN
    SAFE --> LOG

    RUN --> AUD
    RDY --> AUD
    RDY --> LOG
    RUN --> LOG

    SD --> CG
    PRD -.->|"no edge exists:<br/>no product route creates a send"| SD

    style SD fill:#eef2f8,stroke:#1f8a5b,stroke-width:2px
    style NAV fill:#eef2f8,stroke:#2f6fde,stroke-width:2px
    style REG fill:#eef2f8,stroke:#2f6fde,stroke-width:2px
```

Two edges in that diagram carry the design's weight:

- **`RDY -. cache read only .-> NAV`** is dashed because the sidebar never probes. It reads a slot or
  renders `Status unknown`. That is how **R2.9** ("sidebar completes without an outbound HTTP request")
  survives the fact that the sidebar now renders on every page.
- **`PRD -.-> SD`** is drawn as a non-edge deliberately. No product page, no hand-off route and no
  readiness page reaches `save_draft`, because none of them creates an outbound message. The compliance
  chokepoint is preserved by adding nothing that needs it.

### Sequence: a `Tier_Native` page request, cache hit and cache miss

```mermaid
sequenceDiagram
    autonumber
    actor A as Admin browser
    participant AU as auth.require_role("admin")
    participant P as products.product_page
    participant R as readiness.get_or_refresh
    participant C as ReadinessCache (dict + Lock)
    participant PR as Readiness_Prober (_probe)
    participant AR as Action_Runner
    participant X as listmonk (external)
    participant N as nav.build_nav
    participant U as ui.admin_page

    A->>AU: GET /admin/products/listmonk
    AU->>AU: session_user, same-origin (GET: skipped), ROLE_RANK check
    AU->>AU: CURRENT_USER.set(user); REQUEST_CTX.set(path, nav_cookie)
    AU-->>P: user

    P->>P: entry = registry.get("listmonk") or 404
    P->>P: enforce_entry_role(entry, user) -> 403 if rank < entry.route_min_role

    rect rgba(31,138,91,.10)
        note over P,C: CACHE HIT - age 12s < 60s Staleness_Bound
        P->>R: get_or_refresh("listmonk")
        R->>C: get("listmonk")
        C-->>R: Readiness(state=connected, captured_at, age=12)
        R-->>P: Readiness (no probe issued, R4.12)
    end

    rect rgba(194,65,12,.10)
        note over P,X: CACHE MISS - slot absent or age >= 60s
        P->>R: get_or_refresh("listmonk")
        R->>C: get("listmonk")
        C-->>R: None (or age=73)
        R->>PR: _probe(connector_for(entry))
        PR->>X: GET {LISTMONK_BASE_URL}{LISTMONK_PROBE_PATH}<br/>Basic auth, timeout=4s, _NoCrossHostRedirect
        X-->>PR: 200 OK
        PR-->>R: Readiness(connected, 200, duration_ms)
        R->>C: put(readiness) under Lock
        C->>C: prev.state == connected and new != connected ? audit (R9.7)
        R->>R: log one record: key, state, http_status, duration_ms (R12.5)
        R-->>P: Readiness (age 0)
    end

    alt state == "connected"
        P->>AR: run_integration_action("listmonk", "list_subscribers")
        AR->>X: GET /api/subscribers, timeout=10s, read <= 1,000,000 bytes
        X-->>AR: 200 + JSON
        AR-->>P: {"ok": true, "http_status": 200, "data": {...}}
        P->>P: render_records(entry, data) - every value through esc()
    else state != "connected"
        P->>P: body = degraded_panel(entry, readiness)<br/>plain-language reason + variable NAMES only (R9.2)
    end

    P->>U: admin_page("listmonk", body, active="listmonk")
    U->>N: build_nav(role, path, active, pending)
    N->>C: get_cached(k) for each native/linked key - NO probe (R2.9)
    C-->>N: slots or None
    N-->>U: 5 ordered NavGroups, role-filtered, deterministically sorted
    U-->>A: 200 HTML - sidebar + body, no base URL, no credential (R8.2)
```

The two `rect` blocks are the same call (`get_or_refresh`) under the two cache conditions. The page
renderer is allowed to probe because it is admin-guarded and a 4-second wait is acceptable on a product
page. `build_nav`, which runs on *every* page including `/admin`, is not allowed to probe and does not.

---

## Components and Interfaces

### `growth_api/app/actions.py` — the catalog, relocated

```python
"""The Product_Action_Catalog. A leaf module so registry.py can validate against it."""
from __future__ import annotations

# (provider, action) -> (HTTP method, path template, payload mode)
ACTIONS: dict[tuple[str, str], tuple[str, str, str]] = { ... }   # verbatim move from integrations.py

ACTION_KEYS: frozenset[tuple[str, str]] = frozenset(ACTIONS)
READ_KEYS:   frozenset[tuple[str, str]] = frozenset(k for k, v in ACTIONS.items() if v[0] == "GET")
WRITE_KEYS:  frozenset[tuple[str, str]] = frozenset(k for k, v in ACTIONS.items() if v[0] != "GET")

#: Path segments and verbs that would transmit to a person or publish publicly.
TRANSMIT_VOCABULARY: frozenset[str] = frozenset({
    "send", "publish", "broadcast", "deliver", "campaigns", "emails", "messages",
    "notify", "blast", "schedule", "post_now", "transactional", "sms", "push",
})

#: Closed, enumerated exemptions from the write-action naming rule (rule 1 below).
#: (provider, action) -> the written reason the entry is exempt. Never a pattern, never a prefix.
#: An exemption excuses the naming shape only; rule 2 still applies to every exempt entry.
CATALOG_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("posthog", "capture_event"): (
        "A PostHog analytics event is neither a message delivered to a person nor a public "
        "publication, so it falls outside the transmit prohibition rule 1 exists to enforce. "
        "The call creates an event record in PostHog's own event store, which is the record "
        "creation R6.7 permits, and PostHog records can_message_people=False, so R7.7's "
        "precondition does not hold for it."
    ),
}

def catalog_violations() -> list[str]:
    """Return a reason string per catalog entry that could transmit or publish. Empty list == compliant."""
```

`integrations.py` keeps `_ACTIONS = ACTIONS` as a module-level alias so `tests/test_integration_actions.py`
and any existing import continue to work unchanged.

`catalog_violations()` is the machine-checkable form of **R6.7** and **R7.7**. Rules 1 and 2 are asserted
for every member of `WRITE_KEYS`; rule 3 is asserted over `CATALOG_EXEMPTIONS` itself:

1. the action name matches `^create_[a-z0-9_]+$` or `^[a-z0-9_]+_draft$`, **unless** the entry's
   `(provider, action)` pair is a key of `CATALOG_EXEMPTIONS`, in which case rule 1 is skipped for that
   entry alone;
2. no path-template segment, lowercased and stripped of `{...}` placeholders, is in `TRANSMIT_VOCABULARY`;
   and
3. every exemption maps to a non-empty, non-whitespace reason string, and every exempt pair is a member of
   `WRITE_KEYS` — an exemption carrying no written reason, or one naming an action the catalog no longer
   holds, is itself a violation.

Rule 2 applies to every write entry, exempt or not. An exemption excuses a naming shape; it never excuses a
transmitting path. Rule 3 keeps the list honest: it cannot carry a bare key, and it cannot outlive the
action it names.

The exemption mechanism is deliberately a closed, enumerated list of `(provider, action)` pairs rather than
a widened pattern. A pattern exempts every action that happens to match it, including actions nobody has
read yet; the list exempts exactly what it names. Adding a second exemption is therefore a visible diff
carrying a written reason that a reviewer has to approve, which is what makes a single exception safe.

Against today's catalog the only write entries are `postmill/create_post_draft` → `/public/v1/posts`,
`twenty/create_person` → `/rest/people`, `posthog/capture_event` → `/i/v0/e`,
`listmonk/create_subscriber` → `/api/subscribers` and `mautic/create_contact` → `/api/contacts/new`.
`capture_event` is the one entry that fails rule 1 (it is neither `create_*` nor `*_draft`) and is the
single member of `CATALOG_EXEMPTIONS`, recorded under the resolution of Open Question 7. The other four
pass both rules unexempted.

### `growth_api/app/registry.py` — the single source of truth

```python
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Literal, Sequence

from .actions import ACTION_KEYS, READ_KEYS
from .auth import ROLE_RANK

Tier    = Literal["native", "linked", "declared"]
Group   = Literal["Growth", "Content", "Revenue", "Products", "Operations"]
Overlap = Literal["error_tracking", "orchestration", "analytics_bi", "messaging", "none"]
ProbeAuth = Literal["", "none", "bearer", "raw", "basic", "chatwoot", "n8n"]

GROUP_ORDER: tuple[Group, ...] = ("Growth", "Content", "Revenue", "Products", "Operations")
TIERS:       frozenset[str]    = frozenset({"native", "linked", "declared"})
TIER_TEXT:   dict[str, str]    = {"native": "Built in", "linked": "Opens in product", "declared": "Planned"}

#: Placeholder that validate_registry rejects, so an unpinned version cannot reach production (R10.6).
UNPINNED = "UNPINNED"


class RegistryError(RuntimeError):
    """Raised at import of registry.py. Aborts startup before any request is served (R1.8, R1.9, R9.8, R13.3)."""

    def __init__(self, message: str, *, key: str = "", field: str = "") -> None:
        super().__init__(message)
        self.key = key
        self.field = field


@dataclass(frozen=True, slots=True)
class RegistryEntry:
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
    backlog_reason: str = ""       # >= 20 characters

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
        tier_rank = {"native": 0, "linked": 1, "declared": 2}[self.tier]
        return (1, 0, tier_rank, self.label.casefold(), self.key)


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
    """


REGISTRY: tuple[RegistryEntry, ...] = validate_registry(_ENTRIES)
BY_KEY:   dict[str, RegistryEntry]  = {e.key: e for e in REGISTRY}
PROBEABLE: tuple[RegistryEntry, ...] = tuple(e for e in REGISTRY if e.tier in ("native", "linked"))


def get(key: str) -> RegistryEntry | None: ...
def declared_env_names() -> frozenset[str]: ...   # every base_env + probe_path_env + secret env, for safe.py and the .env.example test
def secret_env_names() -> frozenset[str]: ...     # probe_secret_envs | action_secret_envs across all entries
```

#### Validation rules, in the order `validate_registry` applies them

| # | Rule | Criteria |
| --- | --- | --- |
| 1 | `key` matches `^[a-z][a-z0-9_]*$` | R1.2 |
| 2 | Keys are distinct; a duplicate raises `registry: duplicate Registry_Key '<key>' at positions i and j` | **R1.8** |
| 3 | `label`, `version`, `vendored_dir`, `purpose` non-empty; `len(purpose) <= 120`; `version != UNPINNED` | R1.2, R10.6 |
| 4 | `group in GROUP_ORDER`, `tier in TIERS`, `overlap_group` in the five | R1.2, R13.5 |
| 5 | `tier == "native"`: `base_env`, `probe_path_env`, `default_probe_path`, `probe_auth`, `route`, `route_min_role` non-empty; `default_probe_path` starts with exactly one `/`; `route == f"/admin/products/{key}"`; `ROLE_RANK[route_min_role] >= ROLE_RANK["admin"]`; `read_actions` non-empty; every `(key, a)` for `a in read_actions` in `read_keys`; every `(key, a)` for `a in write_actions` in `action_keys` | **R1.3**, R3.3, R6.2 |
| 6 | `tier == "linked"`: `base_env`, `probe_path_env`, `default_probe_path`, `probe_auth`, `handoff_path` non-empty; both paths start with exactly one `/`; `route`, `read_actions`, `write_actions` empty | **R1.4** |
| 7 | `tier in ("native","linked")`: `probe_secret_envs` non-empty unless `probe_auth == "none"`; every env name matches `^[A-Z][A-Z0-9_]*$` | R1.3, R1.4, R4.4 |
| 8 | `tier == "declared"`: `len(backlog_reason) >= 20`; `probe_secret_envs == ()` **and** `action_secret_envs == ()`; `base_env`, `route`, `handoff_path`, `probe_path_env` all empty | **R1.5** |
| 9 | `strict_census`: exactly 19 entries; `{e.key for e in entries if e.tier != "declared"} == FIRST_BATCH`; `{... == "declared"} == BACKLOG_TWELVE` | R1.1, R1.6 |
| 10 | `strict_census`: the four overlap sets equal the required memberships exactly; every other entry is `none` | **R1.7** |

Rule 7 is the one place the requirements under-specify. **R1.4** demands that a `Tier_Linked` entry record
"the Service_Account environment variable names", but PostHog's probe (`/api/health`) needs no credential —
`_configured` already returns `configured=True` with `auth_kind="none"`. Recording a fabricated variable to
satisfy the letter of R1.4 would make **R4.4** report `not_configured` for a product that is genuinely
reachable. The resolution splits the field in two: PostHog records `probe_secret_envs=()` with
`probe_auth="none"` and `action_secret_envs=("POSTHOG_PROJECT_KEY",)`, which is the credential its one
catalog action actually requires. The field is recorded, the names are truthful, and R4.4's "required"
qualifier does the work.

**This split is settled, not pending.** It was put to the user as Open Question 2 and accepted: recording
the credential the product actually needs, under a field name that says what it is for, satisfies R1.4's
intent rather than evading it, while fabricating a probe credential would satisfy R1.4's letter by making
R4.4 report `not_configured` for a reachable product. Rule 7 is therefore enforceable as written, and the
rule-7 row and the resolution of Open Question 2 are kept in step deliberately. See that resolution for the
recorded reasoning.

Rule 5's `ROLE_RANK[route_min_role] >= ROLE_RANK["admin"]` exists so that one shared route can carry a
decorator-level `require_role("admin")` floor plus an in-handler exact check. See
`products.enforce_entry_role` below.

#### Three worked entries

```python
_ENTRIES: tuple[RegistryEntry, ...] = (

    # ---------- Tier_Native ----------
    RegistryEntry(
        key="listmonk",
        label="listmonk",
        group="Growth",
        tier="native",
        overlap_group="messaging",
        version="v5.0.3",                      # read from listmonk-master before the tree is removed
        vendored_dir="listmonk-master",
        purpose="Newsletter lists, subscribers and campaign records.",
        base_env="LISTMONK_BASE_URL",
        probe_path_env="LISTMONK_PROBE_PATH",
        default_probe_path="/api/lists?per_page=1",
        probe_auth="basic",
        probe_secret_envs=("LISTMONK_USERNAME", "LISTMONK_PASSWORD"),
        action_secret_envs=("LISTMONK_USERNAME", "LISTMONK_PASSWORD"),
        route="/admin/products/listmonk",
        route_min_role="admin",
        read_actions=("list_subscribers", "list_campaigns"),
        write_actions=("create_subscriber",),
        can_message_people=True,
        upstream="https://github.com/knadh/listmonk",
    ),

    # ---------- Tier_Linked ----------
    RegistryEntry(
        key="posthog",
        label="PostHog",
        group="Products",
        tier="linked",
        overlap_group="analytics_bi",
        version="1.XX.Y",                      # read from posthog-master before the tree is removed
        vendored_dir="posthog-master",
        purpose="Product analytics: event capture, funnels and retention dashboards.",
        base_env="POSTHOG_BASE_URL",
        probe_path_env="POSTHOG_PROBE_PATH",
        default_probe_path="/api/health",
        probe_auth="none",                     # health probe needs no credential
        probe_secret_envs=(),                  # permitted only because probe_auth == "none" (rule 7)
        action_secret_envs=("POSTHOG_PROJECT_KEY",),
        handoff_path="/",
        memory_note="see README 'Heavy products' - figure taken from PostHog's own deployment docs",
        upstream="https://github.com/PostHog/posthog",
    ),

    # ---------- Tier_Declared ----------
    RegistryEntry(
        key="sentry",
        label="Sentry",
        group="Operations",
        tier="declared",
        overlap_group="error_tracking",
        version="25.X.Y",                      # read from sentry-master before the tree is removed
        vendored_dir="sentry-master",
        purpose="Application error and performance monitoring.",
        backlog_reason=(
            "Overlaps GlitchTip for error_tracking; no winner chosen in this feature and no "
            "separately sized host exists for it yet."
        ),
        memory_note="see README 'Heavy products'",
        upstream="https://github.com/getsentry/sentry",
    ),

    # ... 16 further entries ...
)
```

**The version strings above are shaped placeholders, not facts.** This document does not know the pinned
version of any vendored tree, and inventing one would defeat **R10.6** and **R10.7**. Implementation reads
each version from the tree itself, in this lookup order, and records it verbatim:

1. `.git` present in the tree → `git -C <tree> rev-parse HEAD` (full sha);
2. else the ecosystem manifest — `package.json` `version`, `pyproject.toml`/`setup.py` version,
   `composer.json` `version`, `go.mod` module version, `VERSION`, `project.clj`/`deps.edn`;
3. else the newest version string in the tree's `CHANGELOG`;
4. else `UNPINNED`, which `validate_registry` rejects, so the omission cannot ship.

**Ordering constraint on implementation:** all nineteen versions must be read and committed to
`registry.py` *before* any vendored tree is removed from the working tree. The trees cannot be
re-downloaded from here.

### `growth_api/app/nav.py` — the `NAV` replacement

```python
from __future__ import annotations

from dataclasses import dataclass

from .auth import ROLE_RANK
from .registry import GROUP_ORDER, PROBEABLE, REGISTRY, Group, RegistryEntry


@dataclass(frozen=True, slots=True)
class PageEntry:
    """A first-party Growth OS page: Legacy_Nav or Legacy_Unlisted_Route."""
    key: str
    href: str
    label: str
    min_role: str
    group: Group
    order_hint: int


@dataclass(frozen=True, slots=True)
class NavItem:
    key: str
    href: str | None        # None for Tier_Declared: rendered as text, never a link (R2.10)
    label: str
    min_role: str
    group: Group
    marker: str = ""        # tier text and/or readiness label with age
    title: str = ""         # hover text: backlog reason, or the governance caution
    badge: int | None = None
    sort_key: tuple[int, int, int, str, str] = (0, 0, 0, "", "")


@dataclass(frozen=True, slots=True)
class NavGroup:
    name: Group
    items: tuple[NavItem, ...]
    collapsed: bool         # from the vq_nav cookie


# Legacy_Nav (8) + Legacy_Unlisted_Route (3). order_hint preserves the familiar within-group order.
FIRST_PARTY: tuple[PageEntry, ...] = (
    PageEntry("dashboard",    "/admin",              "Dashboard",      "viewer", "Growth",     10),
    PageEntry("studio",       "/admin/studio",       "Content studio", "editor", "Content",    10),
    PageEntry("approvals",    "/approvals",          "Approvals",      "editor", "Content",    20),
    PageEntry("manual",       "/admin/manual",       "Post manually",  "editor", "Content",    30),
    PageEntry("creators",     "/admin/affiliates",   "Creators",       "viewer", "Revenue",    10),
    PageEntry("payouts",      "/admin/payouts",      "Payouts",        "admin",  "Revenue",    20),
    PageEntry("launch",       "/admin/launch",       "Launch",         "editor", "Revenue",    30),
    PageEntry("integrations", "/admin/integrations", "Integrations",   "admin",  "Operations", 10),
    PageEntry("activity",     "/admin/activity",     "Activity",       "admin",  "Operations", 20),
    PageEntry("team",         "/admin/team",         "Team",           "owner",  "Operations", 30),
    PageEntry("account",      "/account",            "My account",     "viewer", "Operations", 40),
)

COLLAPSE_COOKIE = "vq_nav"


def build_nav(
    role: str,
    path: str = "",
    active: str = "",
    pending: int | None = None,
    collapsed: frozenset[str] = frozenset(),
    registry: tuple[RegistryEntry, ...] = REGISTRY,
) -> tuple[tuple[NavGroup, ...], str]:
    """Return the role-filtered, deterministically ordered groups and the active item key.

    Pure. Performs no outbound HTTP (R2.9). Reads the Readiness_Cache only through
    readiness.get_cached, which never probes.
    """


def pending_drafts() -> int | None:
    """Count of status='pending' drafts, or None if the query fails. Never raises (R9.4)."""


def sidebar_marker(entry: RegistryEntry, cached) -> tuple[str, str]:
    """Return (marker, title) for a product entry. cached is a Readiness or None."""
```

#### Derivation pipeline

1. **Candidates.** `[nav_item(p) for p in FIRST_PARTY] + [nav_item(e) for e in registry]`.
   `PageEntry.sort_key = (0, order_hint, 0, label.casefold(), key)`;
   `RegistryEntry.sort_key = (1, 0, tier_rank, label.casefold(), key)`.
   Source rank `0` before `1` keeps first-party pages above product entries inside a group; `tier_rank`
   sinks `Planned` entries to the bottom of their group.
2. **Role filter.** Keep `c` where `ROLE_RANK[role] >= ROLE_RANK[c.min_role]`. Product entries use
   `entry.sidebar_min_role`, which is `admin` or higher for every entry, so **R2.5** holds and **R2.6**
   gives an owner all nineteen.
3. **Group.** Bucket by `c.group`, emit buckets in `GROUP_ORDER`. A bucket with zero visible items is
   omitted — not rendered empty, and not rendered empty and disabled. That is settled, not pending: it was
   put to the user as Open Question 1 and omission was confirmed. A `viewer` therefore renders three groups
   and an `editor` four; from `admin` up all five carry items. See that resolution for why omission is the
   reading of R2.2 that keeps it consistent with R2.3 and R2.5.
4. **Sort.** Within a bucket, `sorted(items, key=lambda i: i.sort_key)`. The key is total — `key` is
   unique by validation rule 2 — so the order is independent of input order. **P13.**
5. **Active.** `next((i.key for g in groups for i in g.items if i.href == path), "") or active`.
   Path match is the normative rule (**R2.7**); the `active` argument is the fallback for sub-paths such
   as `/admin/studio/{batch_id}` that are not themselves nav hrefs.
6. **Badge.** `pending` is attached to the `approvals` item only, and only when `pending > 0`. If the
   caller passed `None` and the approvals item is visible, `admin_page` calls `pending_drafts()` so
   **R2.8** holds on every page rather than only the three that thread the count today.
7. **Marker.** `sidebar_marker` returns the tier text for `declared`, and for `native`/`linked` the tier
   text plus either `"<State> · <age>s"` from a fresh cache slot or `"Status unknown"`. Reads
   `readiness.get_cached` only.

#### Role census (the P2 regression floor)

| Role | Legacy_Nav | Legacy_Unlisted_Route | Product entries | Total |
| --- | --- | --- | --- | --- |
| `viewer` | Dashboard, Creators (2) | My account (1) | 0 | **3** |
| `editor` | + Content studio, Approvals, Post manually, Launch (6) | My account (1) | 0 | **7** |
| `admin` | + Payouts (7) | + Integrations, Activity, My account (3) | 19 | **29** |
| `owner` | + Team (8) | 3 | 19 | **30** |

Legacy_Nav's per-role counts of 2 / 6 / 7 / 8 are preserved exactly (**R2.4**, **P2**). `/account` is a
Legacy_Unlisted_Route at `viewer` rank and is absent from R2.5's omission list, so rendering it for a
viewer is correct.

### `ui.py` — signature preserved, internals replaced

```python
def admin_page(title: str, body: str, active: str = "", pending: int | None = None) -> str:
    """Unchanged signature. Renders the left sidebar instead of the horizontal top nav."""
```

**The signature does not change, and no caller changes.** There are twelve call sites —
`dashboard.py` (1), `studio.py` (2), `launch.py` (2), `affiliates.py` (2), `team.py` (3),
`integrations.py` (1), `main.py` (1) — and every one keeps its existing `active` key string. The new
product pages pass `active=<registry_key>`.

`admin_page` needs two things the signature does not carry: the request path (**R2.7**) and the collapse
cookie. Both arrive through a contextvar set in the one place that already runs on every guarded page:

```python
# auth.py
@dataclass(frozen=True, slots=True)
class RequestCtx:
    path: str
    nav_collapsed: frozenset[str]

REQUEST_CTX: contextvars.ContextVar[RequestCtx | None] = contextvars.ContextVar("request_ctx", default=None)

def require_role(min_role: str):
    async def dep(request: Request):
        ...                                   # unchanged: session, same-origin, rank check
        CURRENT_USER.set(user)
        REQUEST_CTX.set(RequestCtx(request.url.path, _nav_collapsed(request)))   # the one added line
        request.state.user = user
        return user
    return dep

def _nav_collapsed(request: Request) -> frozenset[str]:
    """Parse the vq_nav cookie against the closed GROUP_ORDER vocabulary; ignore anything else."""
    raw = request.cookies.get(nav.COLLAPSE_COOKIE, "")
    return frozenset(t for t in raw.split(".") if t in registry.GROUP_ORDER)
```

Nothing in `require_role`'s authorisation logic moves: the session lookup, the 303/401 split, the
same-origin check and the rank comparison are byte-for-byte as they are today.

#### Sidebar markup

```html
<header><div class=bar>
  <a class=brand href="/admin">Vyom<span>Quant</span> Growth</a>
  <input type=checkbox id=navtoggle class=navtoggle>
  <label for=navtoggle class=menubtn aria-controls=sidebar>Menu</label>
</div></header>
<div class=shell>
  <nav id=sidebar aria-label="Platform navigation">
    <details class=g data-g="Growth" open>
      <summary>Growth</summary>
      <ul>
        <li><a href="/admin" class=on aria-current="page">Dashboard</a></li>
        <li><a href="/admin/products/listmonk">listmonk
              <span class="pill ok">Built in · Connected · 12s</span></a></li>
        <li><a href="/approvals">Approvals <span class=badge>3</span></a></li>
      </ul>
    </details>
    <details class=g data-g="Operations">
      <summary>Operations</summary>
      <ul>
        <li><span class=planned title="Overlaps GlitchTip for error_tracking; ...">Sentry
              <span class=pill>Planned</span></span></li>
      </ul>
    </details>
    <div class=whoami>
      <a href="/account">Asha · owner</a>
      <form method=post action="/logout"><button class=ghost>Sign out</button></form>
    </div>
  </nav>
  <main>…body…</main>
</div>
```

Two different disclosure mechanisms, each chosen because it is the only correct one for its job:

- **Group collapse uses `<details>`/`<summary>`.** The server controls the initial state by emitting
  `open` when the group is not in the cookie set, so the native behaviour is exactly right and no CSS
  override of UA internals is needed.
- **The `<900px` `Menu` disclosure uses a checkbox.** Its default state must depend on the viewport,
  which the server cannot know, so only CSS can express it — and CSS cannot open a closed `<details>`.

```css
/* desktop: sidebar always expanded, no Menu control */
.shell{display:grid;grid-template-columns:248px minmax(0,1fr);gap:0;max-width:1180px;margin:auto}
#sidebar{border-right:1px solid var(--line);background:var(--panel);padding:12px 8px;
         position:sticky;top:48px;align-self:start;max-height:calc(100vh - 48px);overflow-y:auto}
#sidebar ul{list-style:none;margin:2px 0 8px;padding:0}
#sidebar a,#sidebar .planned{display:flex;align-items:center;justify-content:space-between;gap:6px;
         padding:6px 10px;border-radius:8px;color:var(--muted);font-size:14px}
#sidebar a.on{background:var(--chip);color:var(--text);font-weight:600}
#sidebar a[aria-current=page]{box-shadow:inset 2px 0 0 var(--accent)}
#sidebar .planned{color:var(--muted);opacity:.7;cursor:default}
details.g > summary{cursor:pointer;list-style:none;padding:6px 10px;font-size:12px;
         text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
details.g > summary::-webkit-details-marker{display:none}
.navtoggle,.menubtn{display:none}
.whoami{border-top:1px solid var(--line);margin-top:10px;padding:10px}

/* below 900px: sidebar collapsed behind Menu (R2.11) */
@media (max-width:899px){
  .shell{grid-template-columns:minmax(0,1fr)}
  .menubtn{display:inline-block;margin-left:auto;padding:6px 10px;border-radius:8px;
           background:var(--chip);color:var(--text);font-size:14px;cursor:pointer}
  #sidebar{display:none;border-right:0;position:static;max-height:none}
  .navtoggle:checked ~ .shell #sidebar{display:block}
}
```

The `:checked ~ .shell #sidebar` selector requires the checkbox to precede `.shell` in document order, so
the input lives in the sticky header and `.shell` is its following sibling.

Collapse persistence needs the cookie to be written when the user toggles a group, and `<details>` toggling
is client-side. A twelve-line inline listener does it, matching the existing inline-script style in
`integrations.py` and `studio.py`:

```html
<script>
(()=>{const q=()=>[...document.querySelectorAll('#sidebar details[data-g]')];
q().forEach(d=>d.addEventListener('toggle',()=>{
  document.cookie='vq_nav='+encodeURIComponent(q().filter(x=>!x.open).map(x=>x.dataset.g).join('.'))
    +';path=/;samesite=lax';}));})();
</script>
```

A session cookie with no `Max-Age`, so the state lives exactly as long as the browser session. With
JavaScript disabled the groups still collapse and expand natively; only persistence is lost — the
degradation is silent and harmless. The server never trusts the value: `_nav_collapsed` intersects it with
`GROUP_ORDER`, so no attacker-controlled string reaches the response body and **R2.12** is unaffected.

**Note on the citation in the task brief:** the brief attributes group-collapse persistence to R2.12.
R2.12 is the HTML-escaping rule; R2.2 requires only that each group be "collapsible". Persistence is
therefore an addition beyond the stated criteria, designed here because it was explicitly requested. It was
put to the user as Open Question 3 and confirmed to ship, so the listener above is part of the feature
rather than a pending proposal. No criterion stands behind the cookie, which that resolution records
plainly rather than leaving a later reader to discover.

## Data Models

Two data models carry this feature: the registry entry, which is static and declared in source, and the
readiness record, which is computed at request time and cached in memory. Neither is persisted.

### Registry entry

`Registry_Entry` in `growth_api/app/registry.py` is a frozen dataclass. One instance per product, all of
them in a single module-level tuple that fixes sidebar order.

| Field | Type | Meaning |
|---|---|---|
| `key` | `str` | `Registry_Key`; stable identifier used in routes and the readiness cache |
| `label` | `str` | Human-readable name rendered in the sidebar and on the product page |
| `group` | `str` | Sidebar group this entry belongs to; must be a member of `GROUP_ORDER` |
| `tier` | `Tier` | One of `Tier_Native`, `Tier_Linked`, `Tier_Declared` |
| `overlap` | `str` | What this product overlaps with elsewhere in the stack |
| `pinned_version` | `str` | The version this integration is designed and tested against |
| `vendored_dir` | `str \| None` | Path of the vendored tree; `None` marks the product as external (Chatwoot is the only such entry) |
| `purpose` | `str` | One-line statement of why the product is in the stack, 120 characters or fewer |
| `min_role` | `str` | Role `require_role` enforces on the product page, its actions and its hand-off |
| `base_url_env` | `str \| None` | Name of the environment variable holding the product origin |
| `cred_envs` | `tuple[str, ...]` | Names of the credential variables the probe and actions require |
| `probe_path_env` | `str \| None` | Name of the variable that may override the probe path |
| `probe_path_default` | `str \| None` | Probe path used when the override variable is unset |
| `handoff_path` | `str \| None` | Path appended to the origin by `/go/{key}` |
| `route` | `str \| None` | In-app route for a `Tier_Native` product surface |
| `actions` | `tuple[str, ...]` | Catalog action names exposed for this product |
| `backlog_reason` | `str \| None` | Why a `Tier_Declared` product is not yet wired, 20 characters or more |

`cred_envs`, `actions` and the other optional fields are declared on every entry; the tier decides which
of them must be populated rather than which exist. Validation of that is a per-tier rule, not a type rule.

### Per-tier required fields

Derived from **R1.2**–**R1.5**. `validate_registry` checks exactly this table and nothing wider.

| Field group | All tiers | `Tier_Native` | `Tier_Linked` | `Tier_Declared` |
|---|---|---|---|---|
| `key`, `label`, `group`, `tier`, `overlap`, `pinned_version`, `purpose` | required | required | required | required |
| `vendored_dir` or the external marker | required | required | required | required |
| `base_url_env` | — | required | required | — |
| `cred_envs` | — | non-empty | non-empty | must be empty |
| `probe_path_env`, `probe_path_default` | — | required | required | — |
| `route` | — | required | — | — |
| `min_role` | — | required | — | — |
| `actions` | — | at least one, at least one of them a read | — | — |
| `handoff_path` | — | — | required | — |
| `backlog_reason` | — | — | — | required, ≥20 chars |

**Note on the `cred_envs` row.** The implemented entry carries that row as the two fields shown in the
`registry.py` section above, `probe_secret_envs` and `action_secret_envs`. The "non-empty" cells mean the
pair taken together: `probe_secret_envs` **may be empty exactly when** the entry records
`probe_auth == "none"`, which is what validation rule 7 permits and what the resolution of Open Question 2
records. PostHog is the entry that exercises it. The `Tier_Declared` "must be empty" cell applies to both
fields with no exception (**R1.5**).

The read-action rule in the `Tier_Native` column is the reason PostHog sits at `Tier_Linked`. Its only
catalog action is `capture_event`, which is a write, so there is nothing a product page could read back to
show the operator that the integration works. A page offering a write button and no verifiable state would
be worse than a hand-off link, so PostHog gets the hand-off (**R1.3**, **R1.4**).

### Readiness record

`Readiness` in `growth_api/app/readiness.py`, also a frozen dataclass:

| Field | Type | Meaning |
|---|---|---|
| `key` | `str` | The `Registry_Key` this record describes |
| `state` | `str` | One of the eight `Readiness_State` values below |
| `http_status` | `int \| None` | Status returned by the product, `None` when no request was made |
| `detail` | `str` | Operator-facing text, constructed only by `safe_detail` |
| `checked_at` | `float` | Monotonic timestamp of the probe |
| `age_seconds` | `int` | Derived from `checked_at`; not stored |

`age_seconds` is computed on read rather than stored, so a record cannot carry a stale age. `checked_at`
uses the monotonic clock because the value is only ever used as a difference, and a wall-clock adjustment
mid-flight would otherwise produce a negative or absurd age.

The eight `Readiness_State` values are `not_configured`, `configuration_error`, `connected`, `auth_error`,
`endpoint_mismatch`, `http_error`, `unreachable` and `probe_error`.

Constants governing the record:

| Constant | Value | Role |
|---|---|---|
| `Staleness_Bound` | 60 s | Age past which a cached record is re-probed |
| `Probe_Timeout` | 4 s | Deadline for a readiness probe |
| `Action_Timeout` | 10 s | Deadline for a product write action |
| `Response_Read_Cap` | 1,000,000 bytes | Maximum body read from a product |

The cache is a module-level `dict[str, Readiness]` guarded by a lock, one per process.

### No new migration

`growth_api/app/sql/` holds exactly `001_schema.sql`, `002_affiliates_referrals_launch.sql`,
`003_content_studio.sql` and `004_users_sessions_audit.sql`. This feature adds no file numbered 005 or
higher, and all four existing files stay byte-identical.

Readiness needs no table. It is in-process state, bounded to 60 s of staleness, and fully reconstructible
by re-probing the product. Persisting it would turn a cache into a durability concern and buy nothing: a
row read from disk is no more trustworthy than a fresh probe, and it would have to be invalidated on the
same 60 s bound anyway.

`audit_log` needs no new column. **R9.7** records a readiness transition out of `connected`, and **R12.6**
records a failed product write action. Both fit the existing `(actor, action, target, detail, created_at)`
row shape — they are new kinds of *row*, not new fields. The product key goes in `target`, the outcome in
`detail` as produced by `safe_detail`.

**R10.9** and **R10.10** are therefore satisfied vacuously: there is no new schema to review for them to
constrain. **R11.6** and **R11.7** are unaffected — migrations continue to run through
`growth_api/app/migrate.py` at startup under the existing advisory lock `727274`, and never through
PostgreSQL container entrypoint init scripts.

### Per-worker cache consequence

The cache lives in process memory, so with more than one Uvicorn worker the behaviour diverges. Two
concurrent requests can report different `age_seconds` for the same product, because each worker probed it
at a different moment. A `Test connection` refresh invalidates only the worker that served the request; the
other workers keep serving their own records until those age out.

The worker count for the current single-instance deployment is **1**. That is confirmed, not assumed: it
was put to the user as Open Question 8 and settled there, and it is what makes the divergence above
unreachable rather than merely tolerated. Moving to multiple workers later means either accepting divergent
ages as cosmetic — each record is still at most 60 s old and still truthful about its own probe — or
relocating the cache to shared storage. Both options are written out under Open Question 8 so that choice
is made against a record rather than from scratch; the constant and the lock are confined to `readiness.py`
so relocating the cache touches one module.

## Error Handling

### Probe outcome to readiness state

From **R4.2**–**R4.10**. The order of rows is the order of evaluation: configuration is checked before any
socket is opened, so a misconfigured product never generates outbound traffic.

| Probe outcome | State | `detail` contents | Criterion |
|---|---|---|---|
| `base_url_env` empty, or its value is not an origin | `not_configured` | the variable name | R4.2 |
| A variable in `cred_envs` is missing | `not_configured` | the missing variable name | R4.3 |
| Probe path does not begin with exactly one `/` | `configuration_error` | the probe path variable name | R4.4 |
| HTTP 200–299 | `connected` | status code | R4.5 |
| HTTP 401 or 403 | `auth_error` | status code | R4.6 |
| HTTP 404 | `endpoint_mismatch` | the probe path variable name | R4.7 |
| Any other non-2xx | `http_error` | the numeric status | R4.8 |
| Timeout past `Probe_Timeout`, or transport failure | `unreachable` | exception type name only | R4.9 |
| Anything else | `probe_error` | exception type name only | R4.10 |

The `configuration_error` row makes no outbound request at all (**R4.4**). A probe path missing its leading
slash, or carrying two, would resolve against the origin in a way the operator did not intend, so the
request is refused rather than sent somewhere unexpected.

`Redirect_Policy`, implemented as `_NoCrossHostRedirect`, applies to every probe and refuses any redirect
that changes scheme, host or port. Without it a product whose origin was misconfigured to a public host
could redirect the probe — carrying its credential header — somewhere the operator never configured.

### The `probe_error` rename

`_probe` in `growth_api/app/integrations.py` currently emits `status="error"` from its catch-all handler.
That value becomes `probe_error`, because the requirements glossary fixes the eight `Readiness_State`
values and `error` is not one of them. The rename is mechanical but has four call sites, all of which must
change together:

| Site | Change |
|---|---|
| `_probe` return, catch-all branch | emit `probe_error` instead of `error` |
| `integration_status()` | read `probe_error` |
| Status-pill rendering on the integrations page in `integrations.py` | map `probe_error` to a pill class |
| Any test asserting on `"error"` | assert on `"probe_error"` |

Missing the pill mapping would render an unstyled pill rather than fail, so the rendering site is the one
to check last.

### Action failure to HTTP response

From **R6.3**–**R6.12**.

| Failure | Status | Response detail | Criterion |
|---|---|---|---|
| Provider/action pair absent from the catalog | 404 | — | R6.3 |
| Payload field outside the action's allow-list | 422 | the accepted field names | R6.4 |
| Required payload field missing or empty | 422 | the accepted field names | R6.4 |
| Payload submitted to a read-only action | 422 | the accepted field names | R6.5 |
| Required service-account variable missing | 424 | the missing variable name | R6.12 |
| Required account identifier missing | 424 | the missing variable name | R6.12 |
| Product returns 401 or 403 | 502 | provider and the product status code | R6.9 |
| Product unreachable | 502 | provider and the exception type name | R6.11 |
| Product returns 429 | 503 | a request to retry later | R6.10 |

The read-only row changes current behaviour: today a payload sent to a read-only action produces 405. 422
is the correct code — the route and method exist and are allowed, it is the body that is unprocessable —
and **R6.5** states it directly. The change is observable to any client that branches on 405, so it is
called out here rather than left to discovery.

The two 502 rows are deliberate. A product rejecting Growth OS's own credential is not the caller's fault
and must not be reported as 401, which would suggest the *operator's* session had expired.

### Non-disclosure guarantee

`safe_detail` in `growth_api/app/safe.py` is the only constructor of user-visible failure text. It accepts
exactly three kinds of input:

1. an exception type name,
2. a product HTTP status code,
3. configuration variable *names*, drawn from the registry.

It accepts no URL, no response body, no response header and no environment value. That is the whole
mechanism behind **R8.2** and **R8.3**: because the function cannot be handed a secret or an origin, no
credential and no configured base URL can reach a rendered page or an error body. Variable names are safe
to show precisely because they are declared in source and already public.

`safe_http_exception` wraps `safe_detail` for use as an `HTTPException` detail, so the HTTP path cannot
bypass the constructor by formatting its own string.

Logs are covered separately. `RedactingFilter` is a `logging.Filter` installed in `main.py`'s `lifespan`.
It scrubs the values of `Authorization`, `api_access_token` and `X-N8N-API-KEY` from log records (**R8.4**).
A filter rather than a formatter, so it applies regardless of which handler emits the record.

### Resolving the R3.8 / R3.4 tension

**R3.8** forbids rendering the configured base URL in the page body. **R3.4** requires a working hand-off
control. A plain anchor to the product origin cannot satisfy both.

The hand-off is therefore a link to the Growth OS route `/go/{key}`, not to the product. That route is
guarded by `require_role` at the registry entry's `min_role`, looks the origin up server-side, and answers
302 to the configured origin joined with `handoff_path`. The page body contains only the Growth OS-relative
path, so **R3.8** holds while the control works.

The redirect forwards no credential and no Growth OS session token — the operator authenticates to the
product itself. The anchor carries `rel="noopener noreferrer"` and `target="_blank"`, so the opened product
page gets no handle on the Growth OS window.

A `Tier_Declared` key, or a key absent from the registry, returns 404 from both `/go/{key}` and
`/admin/products/{key}` (**R3.5**, **R3.7**). A declared product has no origin to redirect to, and a 404 is
the honest answer.

### Startup failure

`validate_registry` runs at import. On a duplicate `key`, or a missing tier-required field from the table
above, it raises `RegistryError` naming the offending `Registry_Key` and the specific field (**R1.8**,
**R1.9**).

Growth OS fails startup rather than serving a partially rendered sidebar (**R9.8**, **R13.3**). A registry
with a duplicate key would render two entries competing for one route, and an entry missing
`probe_path_default` would probe the wrong path and report `endpoint_mismatch` as though the product were
misconfigured. Both failures are silent in the UI and loud at import, which is the right trade: the
registry is static, so an invalid one is a deployment defect that cannot heal at runtime.

## Testing Strategy

### Running the suite

Most tests need a PostgreSQL instance. The command set recorded in `.kiro/steering/growth-os.md` applies
unchanged:

```
docker run -d --rm --name vqpg -e POSTGRES_USER=growth -e POSTGRES_PASSWORD=growth -e POSTGRES_DB=vqtest -p 5433:5432 postgres:16
```

Then, in bash:

```
GROWTH_DB_URL=postgresql://growth:growth@localhost:5433/vqtest pytest -q
```

Or in Windows PowerShell:

```
$env:GROWTH_DB_URL='postgresql://growth:growth@localhost:5433/vqtest'; pytest -q
```

Install dependencies first with `pip install -r growth_api/requirements.txt pytest httpx`, and add
`hypothesis` to that test dependency list. Tables are created by the tests, so no separate migration step
runs before `pytest`.

### Stubbing seams

Two injection points keep the property tests deterministic and offline.

**Transport.** The injectable `_build_opener` in `growth_api/app/integrations.py` is the only way the
readiness layer reaches the network. Every property test binds a stub opener that returns a scripted HTTP
outcome drawn from `{2xx, 401, 403, 404, other 4xx, 5xx, timeout, transport error, unexpected exception}`,
so no property test performs a real network call. The stub also counts calls per key, which is what lets
P8 assert a probe budget and a zero-call sidebar path.

**Clock.** Readiness tests inject a controllable monotonic clock in place of the process clock, so
`Staleness_Bound` behaviour is driven by generated inter-arrival gaps rather than wall-clock timing. A
60-second window is therefore exercised in microseconds and the assertions never flake under a slow CI
machine.

### Property test conventions

Hypothesis is the property-based testing library; no generator framework is written by hand. Each
correctness property is implemented by exactly one property test, configured for a minimum of 100
iterations, and tagged with a comment naming the design property:

```python
# Feature: unified-platform-integration, Property 6: Readiness never reports connected
# without a successful authenticated probe
```

### Property to module map

| Property | Test module | Hypothesis strategies |
| --- | --- | --- |
| P1 Role-gated sidebar | `tests/test_prop_sidebar_roles.py` | `st.builds` over registry entries wrapped in `st.lists`; `st.sampled_from({viewer, editor, admin, owner})` for the role; `st.sampled_from` over the app's request paths |
| P2 No nav regression | `tests/test_prop_nav_regression.py` | `st.sampled_from` for the role; `st.lists(st.builds(...))` for the registry, filtered to valid registries |
| P3 Registry to route consistency | `tests/test_prop_registry_routes.py` | `st.lists(st.builds(...))` for the registry; `st.sampled_from` for the session role and for the tier; `st.booleans` for the authenticated flag |
| P4 Registry validation | `tests/test_prop_registry_validation.py` | `st.lists(st.builds(...))` for entries; `st.dictionaries` with keys deliberately dropped for the missing-field case; `st.text` for key values so duplicates are reachable; `st.sampled_from` for the tier |
| P5 Compliance gate | `tests/test_prop_compliance_gate.py` | `st.lists(st.sampled_from(pattern_phrase_pool))` interleaved with `st.text` to build bodies; `st.sampled_from` for the channel and the draft kind |
| P6 Readiness states | `tests/test_prop_readiness_states.py` | `st.text` for base URL and probe path, plus `st.from_regex` for well-formed origins; `st.booleans` for credential presence; `st.sampled_from` over the nine transport outcomes |
| P7 Secret non-disclosure | `tests/test_prop_secret_leakage.py` | `st.text(alphabet=ascii_letters + digits, min_size=24)` for credentials; `st.from_regex` for base URL hosts; `st.sampled_from` over the rendered surfaces |
| P8 Staleness bound | `tests/test_prop_readiness_cache.py` | `st.lists(st.integers(min_value=0, max_value=300))` for inter-arrival gaps; `st.sampled_from` for the connector key; `st.booleans` for the explicit refresh flag |
| P9 Migration idempotence | `tests/test_prop_migrations_idempotent.py` | `st.integers(min_value=1, max_value=3)` for the repeat count; `st.permutations` over the migration list numbered 005 and higher |
| P10 Label escaping | `tests/test_prop_label_escaping.py` | `st.text` over an alphabet seeded with `<`, `>`, `&`, `"`, `'` and non-ASCII code points, for labels, group names and backlog reasons; `st.builds` to place them in entries |
| P11 Action payload validation | `tests/test_prop_action_payloads.py` | `st.sampled_from` over catalog `(provider, action)` pairs; `st.fixed_dictionaries` for the allowed fields, extended by `st.dictionaries` for extra keys; `st.one_of` for wrong types; `st.just("")` for empty required values |
| P12 Postmill draft | `tests/test_prop_postmill_draft.py` | `st.sampled_from(["draft", "published", "live", None])` plus `st.text` for the free-text fields; `st.builds` for the payload |
| P13 Sidebar determinism | `tests/test_prop_sidebar_determinism.py` | `st.permutations` over the registry entry list; `st.sampled_from` for the role |

### Database requirements

P4, P6 and P12 run purely in-process: `validate_registry`, the readiness state derivation and the Postmill
payload serialiser are pure functions of their inputs once the stub opener is bound, so these three need no
database and no app fixture.

The remaining ten drive the FastAPI app through the test client with a signed-in session, and a session
fixture inserts `users` and `sessions` rows, so P1, P2, P3, P5, P7, P8, P10, P11 and P13 need a live
PostgreSQL instance at `GROWTH_DB_URL`. P9 needs the database for its schema snapshot comparison.

### Example-based tests

These criteria do not vary meaningfully with generated input, so they are covered by single examples rather
than properties.

- **Live product probes (R4).** An integration test issuing a real authenticated probe against a running
  product instance, one example per configured product, skipped unless that product's environment
  variables are set. This is the only test in the suite that touches the network.
- **Compose service list (R11.1).** One assertion on the parsed `docker-compose.yml`: the service set is
  exactly `postgres`, `growth-api`, `n8n`, `caddy`, `backup`.
- **Repository hygiene (R10.1-R10.5, R10.8).** One repository-state test covering `.gitignore` contents, the
  absence of `.bak` files, the absence of a nested duplicate source tree, and a clean `git status
  --porcelain`.
- **Documentation presence (R8, R11, R13).** One assertion per required string in `README.md` and
  `.env.example`.
- **Health endpoint (R11.8).** A smoke test: `GET /health` returns 200 and the stub opener records zero
  calls.
- **Audit rows (R12.1).** One example each for sign-in, sign-out and role change, since the `audit_log` row
  shape does not vary with input.

## Correctness Properties

A property is a characteristic or behavior that should hold true across all valid executions of a system,
essentially a formal statement about what the system should do. Properties serve as the bridge between
human-readable specifications and machine-verifiable correctness guarantees.

### Property 1: Sidebar entries are a subset of what the role permits

Component: the sidebar builder behind the base template. Generator: a valid registry, a role from
`{viewer, editor, admin, owner}`, a request path. Assertion: for every rendered entry,
`Role_Rank[role] >= Role_Rank[entry.min_role]`. Module: `tests/test_prop_sidebar_roles.py`.

**Validates: Requirements 2.3, 2.5, 2.6, 5.3**

### Property 2: No navigation regression against Legacy_Nav

Component: the sidebar builder against the frozen `Legacy_Nav` table. Generator: a role and a valid
registry. Assertion: `legacy_hrefs_for(role)` is a subset of `rendered_hrefs_for(role)`, every shared href
keeps its `Legacy_Nav` label, and the rendered entry count is at least 2 for `viewer`, 6 for `editor`, 7 for
`admin` and 8 for `owner`. Module: `tests/test_prop_nav_regression.py`.

**Validates: Requirements 2.4, 2.5, 2.6**

### Property 3: Registry to route consistency

Component: the registry together with the app route table. Generator: a valid registry, a role, a signed-in
session. Assertion: every rendered href resolves to a route in the app route table and returns a status in
`{200, 303}`, never 404; for every `Tier_Native` route a session below the recorded minimum gets 403, and an
unauthenticated GET gets 303. Module: `tests/test_prop_registry_routes.py`.

**Validates: Requirements 2.1, 3.3, 3.5, 3.7, 5.8, 5.9, 5.10**

### Property 4: Registry keys unique and every entry satisfies its tier's field set

Component: `validate_registry`. Generator: lists of registry entries including missing fields and duplicate
keys. Assertion: validation succeeds iff all keys are distinct and every entry holds exactly its tier's
required field set; on failure the message contains the offending key and field name. Module:
`tests/test_prop_registry_validation.py`.

**Validates: Requirements 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8, 1.9, 13.2, 13.3, 13.7, 13.8**

### Property 5: No outbound send bypasses the compliance gate

Component: the draft persistence path and `compliance.check()`. Generator: message bodies mixing safe
phrases with phrases matching every `BLOCK_PATTERNS` and `WARN_PATTERNS` rule, a channel from the known
set, a draft kind. Assertion: persisted draft status is `rejected` whenever `compliance.check()` reports a
blocking finding; no draft reaches `approved`, `auto_approved` or `sent` while its stored body produces a
blocking finding; every persisted body for a `Public_Channel` content draft contains the ASCI disclaimer
text. Module: `tests/test_prop_compliance_gate.py`.

**Validates: Requirements 7.1, 7.2, 7.3, 7.4, 7.5, 7.6, 7.7, 7.8**

### Property 6: Readiness never reports connected without a successful authenticated probe

Component: the readiness state derivation in `integrations.py`, with a stub opener bound through
`_build_opener`. Generator: a connector configuration (base URL string, probe path string, credential
presence flag) and a stubbed transport outcome from `{2xx, 401, 403, 404, other 4xx, 5xx, timeout,
transport error, unexpected exception}`. Assertion: the reported state is `connected` iff the configuration
is valid, the credential is present and the status falls in 200-299; and the reported state is always one of
the eight defined values. Module: `tests/test_prop_readiness_states.py`.

**Validates: Requirements 4.1, 4.2, 4.3, 4.4, 4.5, 4.6, 4.7, 4.8, 4.9, 4.10**

### Property 7: Secrets and configured base URLs never reach rendered output

Component: every rendered surface, the error handlers and the logging configuration. Generator: random
high-entropy credential values and random base URL hosts bound to the connector environment variables.
Assertion: after rendering the readiness page, every `Tier_Native` product page and each error response, and
after capturing log output, no rendered body, error detail or log record contains any generated credential
value or generated base URL host. Module: `tests/test_prop_secret_leakage.py`.

**Validates: Requirements 8.2, 8.3, 8.4, 3.8**

### Property 8: Readiness staleness bounded and the sidebar makes no network call

Component: the readiness cache and the sidebar render path, with an injected monotonic clock. Generator: a
sequence of page requests with generated inter-arrival gaps. Assertion: the stub transport records at most
one probe per key per 60-second window except on an explicit `Test connection` refresh; every served state
reports an age below 60 s or triggers exactly one refresh; the sidebar render path records zero transport
calls. Module: `tests/test_prop_readiness_cache.py`.

**Validates: Requirements 4.12, 4.13, 4.14, 2.9**

### Property 9: New migrations are idempotent

Component: the migration runner. Generator: a repeat count of 1 to 3 and a shuffled application order of
migrations numbered 005 and higher. Assertion: applying them that many times leaves an identical schema
snapshot and reports no error; files 001 to 004 hash to their committed values. Module:
`tests/test_prop_migrations_idempotent.py`.

This feature adds no migration numbered 005 or higher, so the generated set is empty and the property
reduces to the hash assertion over 001 to 004. The generator is written now so that the next migration this
project adds is covered the day it lands, but nothing in this design creates one.

**Validates: Requirements 10.9, 10.10, 11.6**

### Property 10: Label escaping round trip

Component: the sidebar template's escaping of registry-sourced text. Generator: registry labels, group names
and backlog reasons containing `<`, `>`, `&`, `"`, `'` and non-ASCII characters. Assertion: parsing the
rendered sidebar HTML and reading the entry's text content returns the original label unchanged, and the raw
body contains no unescaped generated metacharacter. Module: `tests/test_prop_label_escaping.py`.

**Validates: Requirements 2.12**

### Property 11: Action payload validation rejects everything outside the allow-list

Component: the action dispatch endpoint and its catalog. Generator: a catalog `(provider, action)` pair plus
a payload built from the action's allowed fields with zero or more extra keys, wrong types, and empty
required values. Assertion: 422 whenever an extra key is present or a required field is missing or empty;
404 for a pair absent from the catalog; 422 for a payload submitted to a read-only action; 424 when a
required service-account variable is empty. Module: `tests/test_prop_action_payloads.py`.

**Validates: Requirements 6.2, 6.3, 6.4, 6.5, 6.12**

### Property 12: Postmill creation always produces a draft

Component: the Postmill action payload serialiser. Generator: Postmill post payloads with every status value
including `published`, `live` and absent. Assertion: the serialised payload always carries
`status == "draft"`. Module: `tests/test_prop_postmill_draft.py`.

**Validates: Requirements 6.6**

### Property 13: Sidebar rendering is order-independent and idempotent

Component: the sidebar builder and its grouping step. Generator: permutations of the registry entry list and
a role. Assertion: the rendered set of `(group, label, href)` triples is identical across permutations;
entries within each group appear in a deterministic order independent of input order; rendering the same
request twice produces byte-identical HTML. Module: `tests/test_prop_sidebar_determinism.py`.

**Validates: Requirements 2.1, 2.2**
---

## Repository Hygiene and Deployment Boundary

### Operational risk: nothing is deleted without explicit confirmation

This section is the most destructive part of the feature, so its three constraints come before the file
lists they govern.

1. **An ignore rule does not untrack an already-tracked path.** Adding `activepieces-main/` to
   `.gitignore` has no effect on a tree that is already in the git index; git keeps tracking it and keeps
   reporting its changes. Each vendored tree that is already tracked needs the ignore rule paired with
   `git rm -r --cached <dir>`, which stages the removal of those paths from version control and leaves the
   working-tree files untouched on disk. The design treats "ignored" and "untracked" as two separate steps
   that must both happen.

2. **The user must be warned and must explicitly confirm before any file or directory is deleted from
   disk.** The eighteen vendored trees are large and this repository has no way to re-download them; a
   deletion is not recoverable from here. The implementer removes nothing on their own initiative. That
   covers the `.bak` files, the nested `vq-growth/` duplicate, and every vendored tree. The permitted
   default action is to stage the untracking and present the deletion commands for the user to approve.

3. **Ordering constraint, already stated in the registry section and repeated here because it is
   irreversible:** every pinned version must be read out of each vendored tree and committed to
   `registry.py` *before* that tree is removed or untracked. Once the tree is gone the version cannot be
   read, and the four-step lookup (git sha, ecosystem manifest, changelog, then `UNPINNED`) has nothing
   left to inspect. Version capture first, removal second, with no overlap.

### `.gitignore` final pattern set

The current `.gitignore` omits `.venv`, `node_modules` and all eighteen vendored directories, and it
carries `backups/` twice. R10.3 requires each pattern to appear exactly once, so the duplicate is removed
rather than left in place. The final pattern set is:

```gitignore
.env
.venv/
node_modules/
__pycache__/
.pytest_cache/
backups/
*.bak

activepieces-main/
analytics-master/
glitchtip-master/
listmonk-master/
mautic-7.x/
metabase-master/
n8n/
novu-next/
openenrich-main/
opentelemetry-collector-main/
posthog-master/
postiz-app-main/
postmill-app-main/
sentry-master/
temporal-main/
twenty-main/
uptime-kuma-master/
windmill-main/
```

`backups/` appears once. Each of the eighteen vendored directories gets its own line rather than a glob,
so the set is auditable against the registry: a tree that is ignored but absent from the registry, or
registered with a `vendored_dir` that is absent from this list, is a mismatch a reviewer can see.

**Traces: R10.1 (vendored trees ignored), R10.2 (local environment and cache directories ignored), R10.3
(each pattern exactly once).**

### Stray files to remove

Thirteen `.bak` files, listed by location so the confirmation prompt can name them.

Repository root (4):

- `.env.example.pre_unified_connectors_20261028_012041.bak`
- `.env.integration.example.pre_auth_patch_20261027_233657.bak`
- `.env.integration.example.pre_auth_patch_20261027_233728.bak`
- `.env.pre_connector_setup_20261028_003504.bak`

`tests/` (2 files).

`growth_api/app/` (7):

- `integrations.py.bak-20261027-221435`
- `integrations.py.bak-actions-20261027-225341`
- `integrations.py.pre_auth_patch_20261027_233657.bak`
- `integrations.py.pre_auth_patch_20261027_233728.bak`
- `integrations.py.pre_dashboard_actions_20261027_231154.bak`
- `integrations.py.pre_ui_upgrade.bak`
- `main.py.pre_integrations.bak`

The `*.bak` ignore rule stops new ones from being committed; it does not remove these. The four root files
and the seven under `growth_api/app/` are editor-era snapshots of files that are now under version
control, so the history already holds what they hold.

**Traces: R10.4, R10.5.**

### Nested duplicate tree

A second `vq-growth/` directory sits inside the repository root, carrying its own copy of unrelated
project trees. It is removed, leaving exactly one Growth OS source tree rooted at `growth_api/`. Until it
is gone, every path-based search and every recursive glob from the root traverses two copies of the
repository, and an import or a test path can resolve against the wrong one.

**Traces: R10.5.**

### `README.md` additions

Four additions, each one a section the registry can be checked against.

**Products and pinned versions.** One row per registry entry: label, upstream URL, pinned version. Nineteen
rows, generated from the registry rather than typed, so a drift between the table and `registry.py` is a
test failure rather than a stale document. **Traces: R10.7, R11.3.**

**Re-obtaining a vendored tree.** The command shape for recovering a removed tree, with the pinned version
as the checkout target:

```bash
git clone <upstream-url> <vendored-dir>
cd <vendored-dir>
git checkout <pinned-version>
```

This is the reason the pinned version has to be captured before removal: the clone is only reproducible if
the version is known. **Traces: R10.7, R10.8.**

**Heavy products.** A subsection recording, for PostHog, Sentry, Temporal, Metabase and Windmill, the
minimum memory that each product's own published documentation states, plus the statement that each one
needs a separately sized host rather than a slot on the Growth OS box. Each row carries the figure, the
upstream documentation URL it was transcribed from, and nothing else. No figure is written from memory or
estimated: at implementation time the implementer opens the cited page and copies what it says, and where
an upstream page states no minimum the cell reads `not stated upstream` instead of a guess. The
attribution column exists so a reader can check the number against its source, and so a figure that
changes upstream can be re-checked.

| Product | Minimum memory (per upstream docs) | Source |
| --- | --- | --- |
| PostHog | transcribed at implementation time | upstream self-host docs URL |
| Sentry | transcribed at implementation time | upstream self-host docs URL |
| Temporal | transcribed at implementation time | upstream deployment docs URL |
| Metabase | transcribed at implementation time | upstream running-Metabase docs URL |
| Windmill | transcribed at implementation time | upstream self-host docs URL |

**Traces: R11.4.**

**Scope sentence.** An explicit sentence, in the README introduction rather than buried in a subsection:
this repository configures and connects products, and it does not install them. It is the prose form of
the deployment boundary below, and it is what tells a reader why `docker-compose.yml` has five services
and nineteen registry entries. **Traces: R11.3.**

### Deployment boundary

**Compose file stays at five services.** `docker-compose.yml` keeps exactly `postgres`, `growth-api`,
`n8n`, `caddy` and `backup`. No service is added for any product in the registry, including the seven that
reach `Tier_Native` or `Tier_Linked`. Onboarding a product changes `registry.py`, `.env` and possibly
`actions.py`; it does not change the compose file. **Traces: R11.1.**

**Products are reached over an origin from the environment.** Every product is addressed through an HTTP or
HTTPS origin supplied by an environment variable, resolved through the registry's `base_url_env`. The
product may run on another host, in another account, or as a vendor-hosted service; the Growth OS
container only needs the origin and whatever credential the entry declares. Nothing in the code assumes a
docker-network service name. **Traces: R11.1, R11.6.**

**Migrations keep their current path.** Schema changes continue to run through `growth_api/app/migrate.py`
at application startup, serialized by the existing PostgreSQL advisory lock `727274`. They are never moved
into PostgreSQL container entrypoint init scripts, which run once on an empty data directory and so would
silently skip every migration on an existing volume. The advisory lock is what makes startup safe if the
worker count is ever raised above 1. **Traces: R11.6.**

**`/health` stays cheap.** `/health` answers 200 from process-local state and probes no product. It is the
container and load-balancer liveness signal, so a slow or unreachable product must not be able to fail it
or stall it. Product reachability is reported by the readiness cache and the admin-guarded readiness page,
which are separate endpoints with separate latency budgets. **Traces: R11.7.**

**`.env.example` enumerates every declared variable.** `.env.example` gains one placeholder line for every
variable name returned by `registry.declared_env_names()`, so the file is derived from the registry rather
than maintained by hand. Every credential placeholder has an empty value. The AWS SSM `SecureString`
parameter paths are documented as paths, so an operator knows where each secret lives, and no stored value
is read back or echoed into the file, the logs, or any page. **Traces: R11.8.**

---

## Design Decisions and Rationale

### 1. Registry as frozen dataclasses in a Python module

**Decision.** The nineteen entries live in `registry.py` as frozen dataclass instances.

**Alternatives.** A TOML or JSON data file loaded at startup; a database table.

**Why they lost.** Source literals get three things a data file cannot. Type checking catches a misspelled
field or a wrong-typed value before the process starts. Import-time validation runs on the module object
itself, so an invalid registry fails at import rather than at first request. And an entry can reference
`ACTION_KEYS` and `ROLE_RANK` directly, so an action key or a role name that no longer exists is an
`ImportError` or a failed validation, not a string that quietly matches nothing. Expressing those
references in TOML or JSON needs a parallel schema plus a resolver, which is more code than the dataclass
it replaces. A database table adds a migration, a read path, and a failure mode on data the application
cannot run without, for data that changes only when someone edits the repository.

### 2. Preserving the `admin_page(title, body, active, pending)` signature

**Decision.** The signature is unchanged; the sidebar gets what it needs from a contextvar.

**Alternatives.** Add parameters and update all twelve call sites.

**Why they lost.** Twelve call sites is twelve diffs on pages that work today, and each one is a chance to
pass the wrong value or drop an argument. The churn also enlarges the review surface for a change whose
visible effect is confined to the sidebar, which makes the actual sidebar logic harder to review. Keeping
the signature means the regression risk is concentrated in one helper rather than spread across twelve
working pages.

### 3. A contextvar for request path and nav cookie

**Decision.** The current request path and the nav-collapse cookie are published into a contextvar that the
sidebar builder reads.

**Alternatives.** Thread two more parameters through every caller; install an ASGI middleware.

**Why they lost.** Threading parameters is decision 2 again, with the same twelve-site churn. A middleware
is a new layer with its own ordering questions for a two-value read. The contextvar has a one-line
insertion point in `require_role`, which already runs on every guarded page, so the value is set exactly
where authorization is already resolved.

**The risk this carries.** The contextvar must be set before any `admin_page` call. A page that renders
without passing through `require_role` would render with no path, so no nav item highlights and the
collapse state falls back to default. The mitigation is that every admin page is guarded, and a test
asserts that an unset contextvar yields a default-but-valid sidebar rather than an exception.

### 4. `<details>`/`<summary>` for group collapse, a CSS checkbox for the `<900px` Menu

**Decision.** Two different mechanisms for two different toggles.

**Alternatives.** One mechanism for both.

**Why they lost.** The server knows the collapse cookie, so it can render `<details open>` or `<details>`
correctly on first paint with no script. The server does not know the viewport, so the mobile Menu toggle
has to be decided in CSS. CSS cannot open a closed `<details>`, so a media query cannot reuse the
`<details>` element for the mobile case; the checkbox-plus-sibling-selector pattern can do what CSS is
able to do. Using `<details>` for both would need script to force the mobile state, and using the checkbox
for both would discard the server-known cookie.

### 5. Cache-only sidebar reads versus probing during render

**Decision.** The sidebar reads the readiness cache and shows `Status unknown` on a miss. It never probes.

**Alternatives.** Probe during sidebar render.

**Why it lost.** This is the R2.9 / R4.14 tension. The sidebar renders on every page, and seven probes at up
to 4 s each per request is not a viable page budget even when every product is healthy. Probing during
render also means an unreachable product slows every page rather than one page. The admin-guarded product
pages and the readiness page own probing: they are entered deliberately, their latency is attributable to
the action the user took, and they are the pages that refresh the cache the sidebar reads.

**Traces: R2.9, R4.14.**

### 6. In-process dict cache versus a database table versus Redis

**Decision.** Readiness lives in an in-process dict guarded by a lock, both confined to `readiness.py`.

**Alternatives.** A PostgreSQL table; a Redis instance.

**Why they lost.** At the recorded worker count of 1 there is exactly one cache, so the per-worker
divergence that would make a shared store necessary is unreachable; the design accepts the divergence as a
known consequence of raising the worker count rather than paying for a shared store now. A table adds a
migration and a write on every probe for data that is rebuilt by probing again. Redis adds a service to a
compose file whose whole premise is that it stays at five services. The cache, its lock, and the TTL
constant are private to `readiness.py`, so moving to a shared store later touches one module and no caller.

### 7. No new migration versus a readiness table

**Decision.** The feature adds no migration.

**Alternatives.** Persist readiness in a new table.

**Why it lost.** Readiness is a reconstructible cache: its entire content can be regenerated by probing.
Persisting it adds a schema object, a migration to review and roll forward, and durability obligations for
a value that is stale the moment the process restarts anyway. The gain would be surviving a restart, and
the cost of not surviving a restart is one probe.

### 8. Moving `_ACTIONS` into `actions.py`

**Decision.** The action catalog moves to `actions.py`, and `integrations.py` keeps `_ACTIONS = ACTIONS` as
an alias.

**Alternatives.** Leave the catalog in `integrations.py` and have the registry import from there.

**Why it lost.** `registry.py` needs the action keys for validation and `integrations.py` needs the registry
for rendering, so leaving the catalog in place creates a `registry` ↔ `integrations` import cycle that
Python resolves only by import order luck. A standalone `actions.py` that neither module's dependencies
point back into breaks the cycle structurally. The `_ACTIONS = ACTIONS` alias means existing imports and
existing tests keep working unchanged, so the relocation is not a breaking change for any caller.

### 9. PostHog at `Tier_Linked`

**Decision.** PostHog is `Tier_Linked`, not `Tier_Native`.

**Alternatives.** Promote it to `Tier_Native` with the page it already qualifies for structurally.

**Why it lost.** `capture_event` is PostHog's only catalog action and it is a write. `Tier_Native` requires a
read action, because a native page needs verifiable state to render and to show back after an action runs.
A native PostHog page would be a write button above an empty panel, with no way for the user to confirm
the event landed. A hand-off link that lands the user in PostHog's own UI, where the event is visible, is
more useful than a page that can act but cannot report.

### 10. The hand-off as a Growth OS `/go/{key}` redirect

**Decision.** `Tier_Linked` hand-offs point at a Growth OS route, `/go/{key}`, which resolves the registry
entry and issues the redirect.

**Alternatives.** Render a direct anchor to the product origin in the page body.

**Why it lost.** A direct anchor has to put the product base URL into the rendered HTML, which R3.8 forbids.
Dropping the link to satisfy R3.8 would break R3.4, which requires a working hand-off. The redirect route
is what lets both hold: the page body contains only an internal path, and the base URL is read from the
environment inside the handler at redirect time.

**Traces: R3.4, R3.8.**

### 11. `catalog_violations()` as a machine-checkable compliance guard

**Decision.** The catalog rules are implemented as a function that returns violations, and a test asserts
the list is empty.

**Alternatives.** State the rules as prose in this document and rely on review.

**Why it lost.** A prose rule is enforced by whoever happens to review the next action that gets added, and
the rules it encodes (no messaging action that sends to a person, no action that publishes publicly
without a draft step) are exactly the ones whose violation is expensive and silent. As a function, the
rule fails in CI on the commit that breaks it, names the offending action key, and needs no reviewer to
have the rule in mind.

The one exemption the catalog needs, `posthog/capture_event`, is carried in the same module as data in
`CATALOG_EXEMPTIONS` with its reason written next to it, so the exception is under the same CI check as the
rule rather than living in review memory. See the resolution of Open Question 7.

**Traces: R6.7, R7.7.**

---

## Open Questions

### 1. Empty sidebar groups — RESOLVED

**The question.** The sidebar pipeline buckets candidates by group and emits the buckets in `GROUP_ORDER`.
No acceptance criterion states what becomes of a bucket holding zero visible items for the signed-in role:
R2.1 fixes where entries come from and R2.2 fixes the five-group vocabulary and the collapsible behaviour,
but neither says whether an empty group is omitted or rendered empty and disabled. The user was asked to
confirm omission.

**Resolved: an empty group is omitted.** A group with zero visible items for the signed-in role does not
appear in the rendered sidebar at all. It is not rendered empty, and it is not rendered empty and disabled.

**The recorded reason.** A visibly empty group invites the user to look for an item their role will never
show. Rendering it disabled is the worse of the two, because it advertises that something exists behind the
group — which is the exact information R2.3 and R2.5 require to be withheld from an under-ranked role. An
omitted group tells the user nothing; a disabled one tells them there is something they cannot have, and
names the category it falls in.

**Which roles this is observable for.** Three of the five groups hold a `viewer`-rank first-party page, so
a `viewer` renders Growth, Revenue and Operations and omits Content and Products: every Content page is
`editor` or above, and every product entry is `admin` or above through `sidebar_min_role`. An `editor`
gains Content and still omits Products. From `admin` up, all five groups carry items. So omission changes
what two of the four roles see, and the Products group is the one that is empty most often.

**How this reads against R2.2.** R2.2's "containing the five Sidebar_Group groups" fixes the group
vocabulary — the sidebar's groups are drawn from exactly those five, emitted in `GROUP_ORDER`, each
collapsible — rather than demanding that all five render for every role. That is the reading this design
takes, and it is the reading that keeps R2.2 consistent with R2.3 and R2.5: for a `viewer`, every Content
and Products entry *must* be omitted, so under the literal reading those two groups could only ever render
as empty shells, and R2.2 would be satisfied by rendering a group whose entire contents R2.5 forbids. The
vocabulary reading puts no criterion in conflict with another; the literal one does.

**The mechanism.** Step 3 of the `nav.py` derivation pipeline. `build_nav` returns only non-empty
`NavGroup` records, so `ui.py` emits no `<details>` element and no `data-g` attribute for an omitted group.
The collapse cookie is unaffected: `_nav_collapsed` intersects the cookie value with `GROUP_ORDER` rather
than with the rendered set, so a cookie naming a group the role cannot see is inert rather than an error.
Determinism is unaffected too — the rendered group set is a function of the role and the registry, not of
input order, so **P13** still holds across permutations.

**Unblocks task 10.2**, whose grouping step omits an empty bucket, and the group-rendering half of task
12.1. **Relates to: R2.1, R2.2, R2.3, R2.5.**

### 2. `Tier_Linked` credential recording — RESOLVED

**The question.** R1.4 requires a `Tier_Linked` entry to record its service-account variable names, but
PostHog's `/api/health` probe needs no credential at all, so a single `secret_envs` field would have to be
either empty, failing R1.4 on its face, or populated with a variable the probe never sends, recording a
falsehood. The design proposed splitting the field: `probe_secret_envs=()` with `probe_auth="none"`, and
`action_secret_envs=("POSTHOG_PROJECT_KEY",)`. The user was asked to confirm that the split satisfies
R1.4's intent rather than only its letter.

**Resolved: the split stands.** PostHog records `probe_secret_envs=()` with `probe_auth="none"` and
`action_secret_envs=("POSTHOG_PROJECT_KEY",)`.

**The recorded reason.** PostHog's `/api/health` endpoint is genuinely unauthenticated. Fabricating a probe
credential purely to satisfy the letter of R1.4 would make readiness report `not_configured` for a product
that is actually reachable, because **R4.4** fires on an empty *required* service-account variable. The
letter of R1.4 would then be bought by making R4.4 report something untrue about a reachable product.
Recording the credential that the product's one catalog action really needs, under a field name that says
what it is for, is what R1.4 asks for: the recorded names are truthful and they are complete. R4.4's
"required" qualifier does the remaining work, distinguishing a credential that is needed from one that is
not.

**This satisfies R1.4's intent rather than evading it.** R1.4 exists so that an operator can tell from the
registry alone which variables they must set to make a `Tier_Linked` product work. The split answers that
question more exactly than one field could: `POSTHOG_PROJECT_KEY` is recorded, and it is recorded against
the catalog action that will fail if it is unset. Nothing R1.4 asks to be recorded is omitted, and nothing
is invented. The reading to reject is the opposite one — a single field populated with a credential the
probe does not send would satisfy R1.4's letter while telling the operator something false about what the
probe does, and would then misreport readiness. An empty `probe_secret_envs` is a recorded fact about an
unauthenticated endpoint, not a missing field.

**The mechanism.** Validation rule 7 in the `registry.py` section enforces the split: `probe_secret_envs`
must be non-empty unless `probe_auth == "none"`, every recorded name must match `^[A-Z][A-Z0-9_]*$`, and
the rule applies to `Tier_Native` and `Tier_Linked` alike. The empty branch is gated on the entry's own
declaration, so it cannot widen quietly: an entry reaches it only by recording in the registry that its
probe sends no credential. Rule 8 keeps `Tier_Declared` entries barred from recording either field
(**R1.5**). `secret_env_names()` unions `probe_secret_envs` and `action_secret_envs`, so both halves reach
`safe.py` redaction and the `.env.example` test; splitting the field narrows nothing downstream.

**Variable names only.** Both fields hold variable *names*. No credential value appears in `registry.py`,
in the README products table, in rendered output or in any log. Values stay in the environment, and
`safe.py` redacts anything matching a declared name out of operator-facing text.

**Unblocks task 4.3**, which authors the nineteen entries, and the rule-7 half of task 4.2. The registry
author records PostHog exactly as above and substitutes no probe credential. **Relates to: R1.4, R4.4.**

### 3. Group-collapse persistence exceeds the criteria — RESOLVED

**The question.** R2.2 requires only that sidebar groups be collapsible, and R2.12 is the HTML-escaping
rule, so neither criterion asks for collapse state to survive a page load. Persisting it in the `vq_nav`
session cookie was designed because it was explicitly requested in the feature discussion, not because a
criterion demands it, and it adds a cookie, a server-side read and the `<details open>` branch in the
renderer. The user was asked to confirm it should ship, or to drop it and keep collapse purely client-side
for this release.

**Resolved: persistence ships.** The `vq_nav` session cookie is kept. Task 12.2 therefore includes the
inline `toggle` listener rather than omitting it, and the conditional second half of that task's
description — "if that decision drops persistence, omit the listener" — does not apply.

**This exceeds the acceptance criteria, and the record says so plainly.** No criterion compels persistence.
R2.2 asks for collapsible groups, which `<details>`/`<summary>` delivers on its own with no cookie and no
script; R2.12 is the HTML-escaping rule and has nothing to say about collapse state surviving a page load.
Persistence is a deliberate addition, kept because it was explicitly requested, not because anything in
requirements.md requires it. A reader auditing this design against the criteria will find no criterion
behind the cookie and should not go looking for one — this paragraph is the answer to that search.

**What it costs, stated so the addition can be reversed cheaply.** Three places, and only three: the
server-side read in `auth._nav_collapsed`, the `<details open>` branch in `ui.py`, and the inline listener
that writes the cookie. Nothing else reads `vq_nav`. Dropping persistence later means deleting those three
and leaving `<details>` to behave natively; no stored state and no migration is involved, because the
cookie is the only place the collapse set ever lives.

**The degradation path is unchanged.** With JavaScript disabled the groups still collapse and expand
natively, and only persistence is lost — the degradation is silent and harmless rather than a broken
sidebar. The cookie carries no `Max-Age`, so the state lives exactly as long as the browser session.

**The server never trusts the cookie.** `_nav_collapsed` intersects the cookie value with `GROUP_ORDER`,
so no attacker-controlled string reaches the response body and **R2.12** is unaffected. A value naming a
group that does not exist, or carrying markup, is discarded by the intersection rather than escaped on the
way out; escaping is the second line, not the first.

**Unblocks task 12.2**, which keeps the listener and the cookie write. **Relates to: R2.2, R2.12.**

### 4. The four unresolved `Overlap_Group` winners — RESOLVED

**The question.** Four groups contain more than one product covering the same job:

- Error tracking: Sentry vs GlitchTip
- Orchestration: n8n vs Windmill vs Activepieces vs Temporal
- Analytics and BI: PostHog vs Metabase vs analytics-master
- Messaging: listmonk vs Mautic vs Novu vs Postiz

The user was asked whether a winner should be picked per group inside this feature, or whether the four
stay unresolved with the registry recording the duplication.

**Resolved: the four stay unresolved in this feature.** No winner is chosen for `error_tracking`,
`orchestration`, `analytics_bi` or `messaging`. Every entry records its `Overlap_Group` value, and no entry
records a winner.

**This is what R13.6 requires, not merely what was convenient.** R13.6 states that the Product_Registry
shall record no winner for those four `Overlap_Group` values in this feature, and the Confirmed scope
decisions in requirements.md record the same thing: the registry records the overlap group per entry so
the duplication stays visible as a pending decision. Choosing a winner here would contradict a criterion
rather than satisfy one. Deferral is the compliant answer as well as the chosen one, which is worth
recording because "deferred" otherwise reads as work left undone.

**The pending decision stays visible in the data.** Validation rule 4 confines `overlap_group` to the five
permitted values, and rule 10 asserts the four memberships exactly against the registry census, so a
product cannot quietly leave its overlap group and an overlap cannot be forgotten by omission. Each
`Tier_Declared` entry's `backlog_reason` names the overlap it belongs to — Sentry's records that it
overlaps GlitchTip for `error_tracking` with no winner chosen — so the duplication is readable from the
sidebar hover text and the README table, not only from the registry source.

**What this feature deliberately does not do, and who owes the decision.** Somebody has to pick one product
per group before more than the seven first-batch products are onboarded. Each additional onboarding commits
credentials, probe code, a page and an `.env.example` row to a product that may lose the comparison, and
that is the cost the deferral trades against: at seven products the duplication is recorded metadata, at
twelve it is duplicated integration work with two sets of credentials to rotate. Nothing in this feature
breaks while the overlap stands, because a `Tier_Declared` entry does nothing except appear in the backlog
— no probe, no route, no credential. This feature records the overlap and stops there: it chooses no
winner, and it builds nothing that assumes one has been chosen.

**Unblocks tasks 4.2 and 4.3** — rule 10 asserts the four memberships, and the registry author records
`Overlap_Group` per entry with no winner for any of the four. **Relates to: R1.7, R13.5, R13.6.**

### 5. Pinned-version sourcing for the twelve `Tier_Declared` products — RESOLVED

**The question.** The four-step lookup (git sha, then ecosystem manifest, then changelog, then `UNPINNED`,
which registry validation rejects) has to run against all nineteen trees, and it must run before any tree
is removed or untracked, because a removed tree cannot be read. The user was asked to accept that ordering
constraint and to record what happens when a tree yields no version at any of the four steps, since
`UNPINNED` fails `validate_registry` by design.

**Resolved: the ordering is confirmed, and an `UNPINNED` row escalates to the user.** Three things are
recorded.

**1. Version capture gates the whole hygiene section.** Task 2.2 — running the capture against all nineteen
products and committing the output to `docs/pinned-versions.md` — is the blocking predecessor of every
subtask of task 18. No tree is removed from disk, and no tree is untracked with `git rm -r --cached`, until
all nineteen versions are captured and committed. This is the same constraint already stated in the
registry section and in operational risk 3 of Repository Hygiene; the three statements are kept in step
deliberately.

**2. An `UNPINNED` row escalates rather than ships.** When a tree yields no version at any of the four
steps, the row lands on the literal `UNPINNED` and the run stops and asks the user rather than shipping
that value. `validate_registry` rejects `UNPINNED` at rule 3 (**R10.6**), so an unresolved tree cannot reach
production in any case; what is recorded here is *when* the gap gets resolved. The user supplies the
version, or explicitly accepts dropping that product to a state the registry will accept, before task 4.3
authors the entries and long before task 18 removes anything. An executor must not invent a
plausible-looking version, must not leave `UNPINNED` sitting in `docs/pinned-versions.md` as a note to fix
later, and must not start task 18 with one outstanding. Escalation belongs at task 2.2, which is the last
point at which the tree is guaranteed to still be on disk to re-inspect.

**3. The ordering is irreversible, which is why it is a gate and not a preference.** A removed tree cannot
be re-read, and this repository cannot re-download it: the eighteen trees are large and no copy is held
here. Capture run after removal does not merely become inconvenient, it becomes impossible — all four
lookup steps need the tree, and none of them has anything left to inspect. Chatwoot is the standing
illustration: it is `vendored_dir="external"`, so its version has to come from its upstream release rather
than from a tree (task 2.1), which is exactly the position every other product would be in after a
premature deletion. The hygiene work is the one part of this feature that cannot be re-run, so it goes
last.

**Unblocks tasks 2.1 and 2.2**, and fixes the task 2.2 → task 18 edge as a hard predecessor rather than a
sequencing preference. **Relates to: R10.6, R10.7, R10.8.**

### 6. Chatwoot has no vendored tree — RESOLVED

**The question.** Chatwoot is recorded as `vendored_dir="external"`. It has no directory in this
repository, so R10.1's ignore rule has nothing to ignore and R10.7's re-obtain instructions have nothing
to re-obtain, and its README row would carry an upstream URL and a pinned version but no local path. The
user was asked to confirm the external-only treatment and to confirm that the README row should state
plainly that no local copy exists.

**Resolved: Chatwoot is `vendored_dir="external"`, and its README row says so.** R10.1's ignore rule and
R10.7's re-obtain instructions do not apply to it. Its row in the products table states plainly that no
local copy exists, and its version comes from its upstream release rather than from a tree.

**The recorded reason: the criteria already exclude it.** Vendored_Tree is defined in the glossary as one
of the eighteen product source directories at the repository root, and Chatwoot is not among them. R10.1
requires ignore entries naming each of those eighteen directories, so an eighteen-line ignore list is
complete by the criterion's own count, and Chatwoot's absence from it is correct rather than an oversight.
R1.2 is the criterion that sanctions the value: it requires "a vendored directory name or the value
`external`", so `external` is a value the requirements name, not an escape hatch this design invented. The
Confirmed scope decisions in requirements.md record the same fact — Chatwoot has no vendored directory and
is external-only.

**R10.7 is satisfied, not waived.** R10.7 requires the README to document how to obtain each product at
its pinned version. For the eighteen trees that is a clone plus a checkout of the recorded version; for
Chatwoot it is the upstream release at the recorded version. The instruction differs in shape, not in
completeness, and the row states that no local copy exists precisely so a reader does not go looking for
a directory that was never here and conclude a tree was deleted. Leaving the row silent would make an
external product indistinguishable from a tree somebody removed without capturing its version.

**The mechanism.** `vendored_dir="external"` is the recorded value, and it is the one value in that field
that names no path. The `.gitignore` pattern set therefore carries eighteen directory lines rather than
nineteen, and the auditability claim in that section reads against the eighteen Vendored_Tree directories:
`external` is the one `vendored_dir` value correctly absent from the list, and every other value must
appear in it. Version capture (task 2.1) runs the four-step lookup against the eighteen trees and takes
Chatwoot's version from its upstream release, because no tree exists for the four steps to inspect. Task
18 removes and untracks eighteen trees; Chatwoot has nothing to remove, so no hygiene step touches it and
no confirmation prompt names it.

**External-only is a statement about the source tree, not the integration depth.** Chatwoot stays
`Tier_Native` with a base URL, a probe path and catalog actions like any other first-batch product. The
deployment boundary already holds that this repository configures and connects rather than installs, and
**R11.2** has every product reached over an environment-supplied origin, so no product's integration
depends on its source sitting at the repository root. Chatwoot is simply the entry where that is already
true today, which is why **R10.6**'s pinned version still applies to it: the version pins what the
integration is designed against, whether or not a tree is present.

**Unblocks task 2.1**, which takes Chatwoot's version from its upstream release rather than a tree, and the
Chatwoot entry in task 4.3. **Relates to: R1.2, R10.1, R10.6, R10.7.**

### 7. `posthog/capture_event` fails `catalog_violations()` rule 1 — RESOLVED

**The question.** Rule 1 requires every write action's key to match `^create_[a-z0-9_]+$` or
`^[a-z0-9_]+_draft$`. `capture_event` matches neither, so the catalog guard reported a violation on an
action that is not what the rule exists to catch: an analytics event is not a message to a person and not a
public publication. Three options were put to the user: (a) rename the action to fit the pattern,
(b) add an explicit exemption list carrying the action key and a written reason, (c) widen rule 1 to admit a
third shape.

**Resolved: option (b).** The user chose the exemption list. Renaming the action does not change what the
call actually does, so (a) buys a passing guard with a less accurate key. Widening rule 1 would weaken the
guard for every action added later, so (c) pays for one exception with permanently looser enforcement. An
explicit exemption keeps the guard tight and makes the single exception auditable.

**The mechanism.** `growth_api/app/actions.py` carries a module-level
`CATALOG_EXEMPTIONS: dict[tuple[str, str], str]` mapping an exempt `(provider, action)` pair to the written
reason it is exempt. It holds exactly one entry, `("posthog", "capture_event")`. `catalog_violations()`
skips rule 1, and only rule 1, for a write entry whose pair is a key of that mapping, applies rule 2 (the
`TRANSMIT_VOCABULARY` path check) to exempt and unexempt entries alike, and reports a violation for any
exemption that carries no written reason or that names a pair absent from `WRITE_KEYS`. The field set and
the three rules are written out in the `actions.py` section of Components and Interfaces; the two
descriptions are kept in step deliberately.

**The recorded reason.** A PostHog analytics event is neither a message delivered to a person nor a public
publication, so it falls outside the transmit prohibition rule 1 exists to enforce. The call creates an
event record in PostHog's own event store, which is the record creation **R6.7** permits; PostHog records
`can_message_people=False`, so **R7.7**'s precondition does not hold for it. Rule 1 is a naming heuristic
that approximates R6.7, and this is the one catalog entry where the heuristic and the requirement disagree.

**A closed list, not a pattern.** The exemption is an enumerated list of pairs on purpose. A widened pattern
would exempt every future action that happened to match it; the list exempts exactly what it names, so a
second exemption is a visible diff carrying a written reason that a reviewer must approve.

**What this does not open.** The exemption changes one naming check on one catalog entry. It adds no route,
no action and no caller. It does not touch `common.save_draft`, `compliance.check()` or the `/approvals`
step, and it creates no path by which a message reaches a person without an approved draft: capturing an
analytics event delivers nothing to anybody. The payload goes to PostHog's event store, and nothing in
PostHog's catalog entry can address a recipient. The transmit-vocabulary rule, which is the check that
would actually catch a send, still applies to `capture_event` and to every other write entry, and `/i/v0/e`
passes it. The compliance gate and the approval step are left exactly as they are.

**Unblocks task 3.3.** The guard test asserts `catalog_violations() == []` with this exemption in place,
and asserts that every member of `WRITE_KEYS` is a record-creation or draft-creation action, with
`capture_event` qualifying as record creation by the reason recorded above. **Relates to: R6.7, R7.7.**

### 8. Worker count — RESOLVED

**The question.** The design records 1 Uvicorn worker, which is what makes the per-worker readiness cache
divergence in decision 6 unreachable rather than merely tolerated. The user was asked to confirm that 1
worker matches the intended deployment, since more than one worker makes the divergence live and puts the
shared-store alternatives in decision 6 back on the table.

**Resolved: the deployment runs 1 Uvicorn worker.** One worker means one readiness cache, which is what
makes the per-worker divergence unreachable. The in-process dict of decision 6 stands, with no shared
store.

**What one worker buys.** With a single process there is exactly one `dict[str, Readiness]` and one lock,
so every request reads the same record for a given `Registry_Key`. **R4.12**'s staleness bound holds per
key for the deployment as a whole rather than per key per worker, and **R4.14**'s `Test connection`
refresh replaces the value that every subsequent request will see. That last point is the one divergence
that would be more than cosmetic: with several workers a refresh replaces the record only in the worker
that served the request, and the others keep serving their own until those age out, so an admin could
press `Test connection`, see the state change, and then see the stale state come back on the next page
load.

**What raising the worker count would mean.** Two options, recorded now so that a later operator is not
choosing blind:

1. **Accept divergent ages as cosmetic.** Two concurrent requests can report different `age_seconds` for
   the same product, because each worker probed it at a different moment. Each record is still at most 60 s
   old and still truthful about its own probe, so **R4.12** and **R4.13** hold per worker and no worker
   reports a state it did not observe. The visible cost is the refresh behaviour above, not an untrue
   reading.
2. **Relocate the cache to shared storage.** The dict, its lock and `Staleness_Bound` are confined to
   `readiness.py` and no caller reaches them, so a relocation touches one module and changes no call site.
   That containment is deliberate: it is what keeps option 1 revisitable instead of a one-way door, and it
   is the reason decision 6 could reject a shared store now without foreclosing one later.

**What one worker does not excuse.** Startup is already safe at any worker count. Migrations run through
`growth_api/app/migrate.py` under the existing advisory lock `727274` (**R11.6**, **R11.7**), so concurrent
workers serialise at startup rather than racing to apply the same file. The worker count is a
readiness-cache question, not a migration question, and raising it reopens neither the migration path nor
the no-new-migration decision. **R11.5** is likewise out of reach of the divergence: a product that is not
deployed reports `not_configured` from its configuration before any socket opens, so that verdict is
identical in every worker no matter how many there are.

**Unblocks task 8.4**, which implements the module-level dict, its lock and `Staleness_Bound` with no
shared store and no migration. **Relates to: R4.12, R4.13, R4.14, R11.5, R11.6, R11.7.**
