"""Property 1: sidebar entries are a subset of what the role permits.

Feature: unified-platform-integration
Property 1: Sidebar entries are a subset of what the role permits
Validates: Requirements 2.3, 2.5, 2.6, 5.3
"""
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import nav
from growth_api.app.auth import ROLE_RANK

from nav_strategies import ROLES, registries


@settings(max_examples=100, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES), path=st.sampled_from(["/admin", "/approvals", "/nope"]))
def test_every_rendered_entry_is_permitted(registry, role, path):
    groups, _active = nav.build_nav(role, path=path, pending=0, registry=registry)
    for group in groups:
        for item in group.items:
            assert ROLE_RANK[role] >= ROLE_RANK[item.min_role], (role, item.key, item.min_role)


@settings(max_examples=50, deadline=None)
@given(registry=registries(min_size=1), role=st.sampled_from(ROLES))
def test_product_entries_never_reach_below_admin(registry, role):
    """Every product entry is admin or above, which is what keeps R2.5 true for a viewer."""
    groups, _ = nav.build_nav(role, pending=0, registry=registry)
    product_keys = {e.key for e in registry}
    shown = [i for g in groups for i in g.items if i.key in product_keys]
    if ROLE_RANK[role] < ROLE_RANK["admin"]:
        assert shown == [], (role, [i.key for i in shown])
    else:
        assert len(shown) == len(product_keys)


@settings(max_examples=50, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES))
def test_no_group_is_rendered_empty(registry, role):
    """An empty group is omitted, never rendered as a shell (Open Question 1)."""
    groups, _ = nav.build_nav(role, pending=0, registry=registry)
    for group in groups:
        assert group.items, group.name
