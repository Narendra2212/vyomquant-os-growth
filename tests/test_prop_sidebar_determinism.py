"""Property 13: sidebar rendering is order-independent and idempotent.

Feature: unified-platform-integration
Property 13: Sidebar rendering is order-independent and idempotent
Validates: Requirements 2.1, 2.2
"""
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import nav

from nav_strategies import ROLES, registries


def shape(groups):
    return [(g.name, tuple((i.group, i.label, i.href) for i in g.items)) for g in groups]


@settings(max_examples=75, deadline=None)
@given(registry=registries(min_size=2), role=st.sampled_from(ROLES), data=st.data())
def test_registry_order_does_not_change_the_sidebar(registry, role, data):
    shuffled = tuple(data.draw(st.permutations(list(registry))))
    a, _ = nav.build_nav(role, pending=0, registry=registry)
    b, _ = nav.build_nav(role, pending=0, registry=shuffled)
    assert shape(a) == shape(b)


@settings(max_examples=50, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES))
def test_rendering_twice_is_identical(registry, role):
    a, act_a = nav.build_nav(role, path="/admin", pending=0, registry=registry)
    b, act_b = nav.build_nav(role, path="/admin", pending=0, registry=registry)
    assert shape(a) == shape(b) and act_a == act_b


@settings(max_examples=50, deadline=None)
@given(registry=registries(), role=st.sampled_from(ROLES))
def test_groups_follow_the_declared_group_order(registry, role):
    from growth_api.app.registry import GROUP_ORDER

    groups, _ = nav.build_nav(role, pending=0, registry=registry)
    names = [g.name for g in groups]
    assert names == [n for n in GROUP_ORDER if n in names]
