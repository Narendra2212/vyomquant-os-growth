"""Sidebar derivation: the replacement for the hardcoded NAV list in ui.py.

Requirement 2. One sidebar, generated from two sources: the first-party page list below and
the Product_Registry. Nothing here renders HTML; ui.py does that. Keeping the derivation
separate is what makes it testable for role filtering and determinism without parsing markup.

build_nav performs no outbound HTTP (R2.9). It reads readiness through get_cached, which never
probes, so a product page can be slow but the sidebar never is.

readiness is imported inside the functions that need it, not at module scope. ui imports nav,
and readiness reaches integrations which imports ui, so a module-level import here would close
a cycle. The deferred import keeps nav usable from ui.
"""
from __future__ import annotations

from dataclasses import dataclass

from .auth import NAV_COLLAPSE_COOKIE, ROLE_RANK
from .registry import GROUP_ORDER, REGISTRY, RegistryEntry

#: Session cookie naming the collapsed groups. Owned by auth, re-exported for ui and tests.
COLLAPSE_COOKIE = NAV_COLLAPSE_COOKIE


@dataclass(frozen=True, slots=True)
class PageEntry:
    """A first-party Growth OS page: Legacy_Nav or Legacy_Unlisted_Route."""

    key: str
    href: str
    label: str
    min_role: str
    group: str
    order_hint: int

    @property
    def sort_key(self) -> tuple[int, int, int, str, str]:
        """Source rank 0 keeps first-party pages above products inside a group."""
        return (0, self.order_hint, 0, self.label.casefold(), self.key)


@dataclass(frozen=True, slots=True)
class NavItem:
    key: str
    href: str | None
    label: str
    min_role: str
    group: str
    marker: str = ""
    title: str = ""
    badge: int | None = None
    sort_key: tuple[int, int, int, str, str] = (0, 0, 0, "", "")


@dataclass(frozen=True, slots=True)
class NavGroup:
    name: str
    items: tuple[NavItem, ...]
    collapsed: bool


#: Legacy_Nav (8) plus Legacy_Unlisted_Route (3). order_hint preserves the familiar order
#: within each group, so no role sees an entry move relative to the old horizontal nav.
FIRST_PARTY: tuple[PageEntry, ...] = (
    PageEntry("dashboard", "/admin", "Dashboard", "viewer", "Growth", 10),
    PageEntry("company", "/admin/company", "AI Company", "viewer", "Growth", 12),
    PageEntry("company_approvals", "/admin/company/approvals", "Agent approvals", "manager",
              "Growth", 13),
    PageEntry("crypto_news", "/admin/crypto-news", "Crypto News", "viewer", "Growth", 15),
    # Task management. 'viewer' because a member must reach their own assignments; the team
    # dashboard and every write are gated inside tasks.py, where the rule can express "the
    # person this task is assigned to" -- which a route-level role floor cannot.
    PageEntry("tasks", "/admin/tasks", "Tasks", "viewer", "Growth", 20),
    # The content workspace (workspace.py): one workflow in five stages. These six entries
    # replace the eleven standalone content pages that used to sit here -- studio, video
    # pipeline, Veo, creative studio, media library, two approval queues, social publishing,
    # autopilot and two manual-posting pages. Every one of those pages is still reachable, as a
    # tab of the stage it belongs to, and shows the stage bar at the top.
    PageEntry("pipeline", "/admin/pipeline", "Content pipeline", "viewer", "Content", 5),
    PageEntry("setup", "/admin/pipeline/setup", "1 · Setup", "viewer", "Content", 10),
    PageEntry("create", "/admin/pipeline/create", "2 · Create", "viewer", "Content", 20),
    # Articles for the website, from idea to live page. Also a tab of Create (workspace.py).
    PageEntry("blog", "/admin/pipeline/blog", "Blog", "viewer", "Content", 25),
    # The one Review inbox: social posts and email/outreach drafts together. Carries the badge.
    PageEntry("review", "/admin/pipeline/review", "3 · Review", "viewer", "Content", 30),
    PageEntry("publish", "/admin/pipeline/publish", "4 · Publish", "viewer", "Content", 40),
    PageEntry("results", "/admin/pipeline/results", "5 · Results", "viewer", "Content", 50),
    PageEntry("creators", "/admin/affiliates", "Creators", "viewer", "Revenue", 10),
    PageEntry("payouts", "/admin/payouts", "Payouts", "admin", "Revenue", 20),
    PageEntry("launch", "/admin/launch", "Launch", "editor", "Revenue", 30),
    PageEntry("integrations", "/admin/integrations", "Integrations", "admin", "Operations", 10),
    PageEntry("readiness", "/admin/readiness", "Readiness", "admin", "Operations", 15),
    PageEntry("activity", "/admin/activity", "Activity", "admin", "Operations", 20),
    # Added by the Growth OS expansion. order_hint places them after the pre-existing
    # Operations entries, so nothing a role already saw has moved relative to anything else --
    # which is the property test_prop_nav_regression asserts.
    PageEntry("jobs", "/admin/jobs", "Background jobs", "admin", "Operations", 25),
    PageEntry("team", "/admin/team", "Team", "owner", "Operations", 30),
    PageEntry("notifications", "/admin/notifications", "Notifications", "viewer",
              "Operations", 35),
    PageEntry("account", "/account", "My account", "viewer", "Operations", 40),
    PageEntry("workspaces", "/admin/workspaces", "Workspaces", "viewer", "Operations", 45),
)

#: The Review entry is the only one that carries a count: everything waiting in its inbox.
BADGE_KEY = "review"


def pending_drafts() -> int | None:
    """Count of items waiting in the Review inbox, or None when the query fails.

    Never raises. The sidebar renders on every page, so a database hiccup must cost the badge
    and nothing else (R9.4). Social posts awaiting review and email/outreach drafts both count,
    because both are decided in the same inbox.
    """
    from . import workspace

    return workspace.review_count()


def sidebar_marker(entry: RegistryEntry, cached) -> tuple[str, str]:
    """Return (marker, title) for a product entry. cached is a Readiness or None."""
    if entry.tier == "declared":
        return entry.tier_text, entry.backlog_reason
    if cached is None:
        return entry.tier_text, "Status unknown: no probe has run yet."
    marker = cached.state + " " + str(cached.age_seconds) + "s"
    return marker, entry.tier_text + ": " + cached.detail


def _product_item(entry: RegistryEntry) -> NavItem:
    """One sidebar item for a registry entry, reading cached readiness only."""
    try:
        from . import readiness

        cached = readiness.get_cached(entry.key)
    except Exception:
        cached = None
    marker, title = sidebar_marker(entry, cached)
    href = None if entry.tier == "declared" else "/admin/products/" + entry.key
    return NavItem(
        key=entry.key,
        href=href,
        label=entry.label,
        min_role=entry.sidebar_min_role,
        group=entry.group,
        marker=marker,
        title=title,
        sort_key=entry.sort_key,
    )


def _page_item(page: PageEntry) -> NavItem:
    return NavItem(
        key=page.key,
        href=page.href,
        label=page.label,
        min_role=page.min_role,
        group=page.group,
        sort_key=page.sort_key,
    )


def build_nav(
    role: str,
    path: str = "",
    active: str = "",
    pending: int | None = None,
    collapsed: frozenset = frozenset(),
    registry: tuple[RegistryEntry, ...] = REGISTRY,
) -> tuple[tuple[NavGroup, ...], str]:
    """Role-filtered, deterministically ordered sidebar groups plus the active item key.

    Pure apart from the readiness cache read and the optional pending count. Issues no
    outbound HTTP request (R2.9).
    """
    rank = ROLE_RANK.get(role, 0)

    # 1. Candidates from both sources.
    candidates = [_page_item(p) for p in FIRST_PARTY]
    candidates += [_product_item(e) for e in registry]

    # 2. Role filter. An entry the role cannot reach is omitted, never disabled: a disabled
    #    entry would advertise what R2.3 and R2.5 require to be withheld.
    visible = [c for c in candidates if rank >= ROLE_RANK.get(c.min_role, 99)]

    # 3. Badge, attached to the approvals entry only and only when it is above zero.
    if any(c.key == BADGE_KEY for c in visible):
        count = pending_drafts() if pending is None else pending
        if count:
            visible = [
                NavItem(**{**_as_dict(c), "badge": count}) if c.key == BADGE_KEY else c
                for c in visible
            ]

    # 4. Group, emitting in GROUP_ORDER and omitting an empty bucket.
    # 5. Sort within each group by the total sort key, so output does not depend on input
    #    order (Property 13).
    groups = []
    for name in GROUP_ORDER:
        items = tuple(sorted((c for c in visible if c.group == name), key=lambda i: i.sort_key))
        if items:
            groups.append(NavGroup(name=name, items=items, collapsed=name in collapsed))

    # 6. Active entry: path equality is normative, with the caller hint as the fallback for a
    #    sub-path such as /admin/studio/{batch_id} that is not itself a nav href.
    active_key = ""
    if path:
        for group in groups:
            for item in group.items:
                if item.href == path:
                    active_key = item.key
                    break
            if active_key:
                break
    return tuple(groups), active_key or active


def _as_dict(item: NavItem) -> dict:
    """Field mapping for a slots dataclass, which has no __dict__."""
    return {
        "key": item.key,
        "href": item.href,
        "label": item.label,
        "min_role": item.min_role,
        "group": item.group,
        "marker": item.marker,
        "title": item.title,
        "badge": item.badge,
        "sort_key": item.sort_key,
    }
