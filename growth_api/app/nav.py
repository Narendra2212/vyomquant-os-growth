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
    # Task management. 'viewer' because a member must reach their own assignments; the team
    # dashboard and every write are gated inside tasks.py, where the rule can express "the
    # person this task is assigned to" -- which a route-level role floor cannot.
    PageEntry("tasks", "/admin/tasks", "Tasks", "viewer", "Growth", 20),
    # The guided pipeline: Setup -> Create -> Review -> Publish -> Results. First in Content
    # because it is the entry point; every page below it is a detail view one of its steps
    # links to. order_hint 5 sits above everything, so nothing existing moves.
    PageEntry("pipeline", "/admin/pipeline", "Content pipeline", "viewer", "Content", 5),
    PageEntry("studio", "/admin/studio", "Content studio", "editor", "Content", 10),
    # Veo Video Studio. 'viewer' so the provider status and the spend trail are readable by
    # anyone in the admin area -- a generation budget nobody can see is a budget nobody checks.
    # Every billable action (generate, retry) requires 'editor' and the budget requires
    # 'admin', gated on the routes themselves where the refusal can explain itself.
    #
    # order_hint 12 puts it between the content studio and the media library: it produces
    # footage the library then holds, so that is where an operator looks for it. Nothing a role
    # already saw moves relative to anything else, which is what test_prop_nav_regression
    # asserts.
    PageEntry("video", "/admin/video", "Video pipeline", "viewer", "Content", 11),
    PageEntry("veo", "/admin/veo", "Veo video studio", "viewer", "Content", 12),
    # Creative Production Studio: OBS recording, Vizard clipping, Adobe Express design, and the
    # creative cost trail. 'viewer' for the same reason the Veo studio is -- provider status and
    # spend must be readable by anyone in the admin area, because a budget nobody can see is a
    # budget nobody checks. Every billable action requires 'editor' and budgets require 'admin',
    # gated on the routes themselves where the refusal can explain itself.
    #
    # order_hint 13 puts it between the Veo studio and the media library: it produces footage
    # and graphics the library then holds, so that is where an operator looks for it. 13 rather
    # than 14 or 20 so that nothing a role already saw moves relative to anything else, which is
    # what test_prop_nav_regression asserts.
    PageEntry("creative", "/admin/creative", "Creative studio", "viewer", "Content", 13),
    # Media library. 'viewer' so anyone who can read the admin area can see what exists;
    # uploading and planning destinations require 'editor', gated on the routes themselves.
    PageEntry("media", "/admin/media", "Media library", "viewer", "Content", 15),
    PageEntry("approvals", "/approvals", "Approvals", "editor", "Content", 20),
    # Publishing approvals. 'viewer' so the queue is readable; every decision is gated on
    # `manager` inside publishing.py, where the refusal can explain itself.
    PageEntry("publishing", "/admin/publishing", "Publishing approvals", "viewer",
              "Content", 25),
    # Social publishing: connecting and governing destinations across Reddit, X, Discord and
    # Telegram. 'viewer' so connection health and provider status are readable by anyone in the
    # admin area -- a credential nobody can see is a credential nobody notices has expired.
    # Storing a credential requires 'admin' and recording a community's rules requires 'manager',
    # both gated on the routes themselves where the refusal can explain itself.
    #
    # Deliberately NOT a second approval queue. order_hint 26 puts it immediately after
    # Publishing approvals, which is where an operator looks after finding that a destination has
    # nowhere to publish to, and 26 rather than 30 so nothing a role already saw moves relative
    # to anything else -- the property test_prop_nav_regression asserts.
    PageEntry("social", "/admin/social", "Social publishing", "viewer", "Content", 26),
    # Content autopilot: scheduled AI drafting that files items into the approval queue. After
    # Social publishing (26) and before Post manually (30), so nothing existing moves.
    PageEntry("autopilot", "/admin/autopilot", "Content autopilot", "viewer", "Content", 27),
    PageEntry("manual", "/admin/manual", "Post manually", "editor", "Content", 30),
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
)

#: The approvals entry is the only one that carries a count.
BADGE_KEY = "approvals"


def pending_drafts() -> int | None:
    """Count of drafts awaiting a decision, or None when the query fails.

    Never raises. The sidebar renders on every page, so a database hiccup must cost the badge
    and nothing else (R9.4).
    """
    try:
        from .db import one

        row = one("SELECT count(*) AS n FROM drafts WHERE status = %s", ("pending",))
        return int(row["n"]) if row else 0
    except Exception:
        return None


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
