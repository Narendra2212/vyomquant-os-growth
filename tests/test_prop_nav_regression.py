"""Property 2: no navigation regression against Legacy_Nav.

Feature: unified-platform-integration
Property 2: No navigation regression against Legacy_Nav
Validates: Requirements 2.4, 2.5, 2.6
"""
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import nav

from nav_strategies import ROLES, registries

#: Legacy_Nav as it stood before this feature: (href, label, minimum role).
LEGACY_NAV = (
    ("/admin", "Dashboard", "viewer"),
    ("/admin/studio", "Content studio", "editor"),
    ("/approvals", "Approvals", "editor"),
    ("/admin/manual", "Post manually", "editor"),
    ("/admin/affiliates", "Creators", "viewer"),
    ("/admin/payouts", "Payouts", "admin"),
    ("/admin/launch", "Launch", "editor"),
    ("/admin/team", "Team", "owner"),
)

RANK = {"viewer": 1, "editor": 2, "admin": 3, "owner": 4}

#: Entry counts Legacy_Nav rendered per role. The sidebar must never render fewer.
LEGACY_COUNTS = {"viewer": 2, "editor": 6, "admin": 7, "owner": 8}


def legacy_for(role):
    return [(href, label) for href, label, need in LEGACY_NAV if RANK[role] >= RANK[need]]


@settings(max_examples=100, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES))
def test_every_legacy_entry_survives_with_its_label(registry, role):
    groups, _ = nav.build_nav(role, pending=0, registry=registry)
    rendered = {(i.href, i.label) for g in groups for i in g.items}
    for pair in legacy_for(role):
        assert pair in rendered, (role, pair)


@settings(max_examples=50, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES))
def test_entry_count_never_falls_below_legacy(registry, role):
    groups, _ = nav.build_nav(role, pending=0, registry=registry)
    count = sum(len(g.items) for g in groups)
    assert count >= LEGACY_COUNTS[role], (role, count)


@settings(max_examples=50, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES))
def test_a_role_never_sees_an_entry_above_its_rank(registry, role):
    """The converse of the regression check: no entry leaks downward (R2.5)."""
    groups, _ = nav.build_nav(role, pending=0, registry=registry)
    rendered = {i.href for g in groups for i in g.items}
    for href, _label, need in LEGACY_NAV:
        if RANK[role] < RANK[need]:
            assert href not in rendered, (role, href, need)
