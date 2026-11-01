"""Property 4: registry keys unique and every entry satisfies its tier field set.

Feature: unified-platform-integration
Property 4: Registry keys unique and every entry satisfies its tier field set
Validates: Requirements 1.2, 1.3, 1.4, 1.5, 1.8, 1.9, 13.2, 13.3, 13.7, 13.8

strict_census=False throughout: rules 9 and 10 assert the nineteen-entry census, which a
generated list cannot satisfy. Rules 1-8 are what this property is about.
"""
import dataclasses

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app.registry import (
    UNPINNED,
    RegistryEntry,
    RegistryError,
    validate_registry,
)

from nav_strategies import entries, registries


def check(items):
    """Validate against a catalog derived from the entries themselves.

    Rules 1-8 are about the field sets, not about which actions the real catalog holds.
    validate_registry takes action_keys and read_keys precisely so a generated registry can
    be self-consistent; the real catalog membership check is covered separately below and
    enforced at import, since REGISTRY is validated against the real ACTION_KEYS.
    """
    items = list(items)
    read_keys = frozenset((e.key, a) for e in items for a in e.read_actions)
    action_keys = read_keys | frozenset(
        (e.key, a) for e in items for a in e.write_actions
    )
    return validate_registry(
        items, action_keys=action_keys, read_keys=read_keys, strict_census=False
    )


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="native"), unknown=st.text(alphabet="xyz", min_size=3, max_size=6))
def test_a_read_action_absent_from_the_real_catalog_is_rejected(entry, unknown):
    """Rule 5 / R6.2, checked against the real ACTION_KEYS rather than a derived set."""
    from growth_api.app.actions import ACTION_KEYS, READ_KEYS

    candidate = dataclasses.replace(entry, read_actions=(unknown,))
    with pytest.raises(RegistryError) as exc:
        validate_registry(
            [candidate], action_keys=ACTION_KEYS, read_keys=READ_KEYS, strict_census=False
        )
    assert exc.value.field == "read_actions"


@settings(max_examples=100, deadline=None)
@given(registry=registries())
def test_a_valid_registry_passes_and_is_returned_sorted(registry):
    """The generator must really produce valid registries, or every assertion below is vacuous."""
    out = check(registry)
    assert set(out) == set(registry)
    assert list(out) == sorted(registry, key=lambda e: e.sort_key)


@settings(max_examples=75, deadline=None)
@given(entry=entries(), suffix=st.text(alphabet="abc", min_size=1, max_size=3))
def test_a_duplicate_key_is_rejected_and_named(entry, suffix):
    """Rule 2 / R1.8. The message must name the duplicated key."""
    twin = dataclasses.replace(entry, label=entry.label + suffix)
    with pytest.raises(RegistryError) as exc:
        check([entry, twin])
    assert exc.value.key == entry.key
    assert entry.key in str(exc.value)


@settings(max_examples=75, deadline=None)
@given(entry=entries(), bad=st.sampled_from(["Upper", "9lead", "has-dash", "has space", ""]))
def test_a_malformed_key_is_rejected(entry, bad):
    """Rule 1 / R1.2."""
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, key=bad)])


@settings(max_examples=75, deadline=None)
@given(entry=entries(), field=st.sampled_from(["label", "version", "vendored_dir", "purpose"]))
def test_an_empty_common_field_is_rejected_and_named(entry, field):
    """Rule 3 / R1.2. R1.9 and R13.3 require the field name in the error."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, **{field: ""})])
    assert exc.value.field == field
    assert field in str(exc.value)


@settings(max_examples=50, deadline=None)
@given(entry=entries())
def test_the_unpinned_placeholder_is_rejected(entry):
    """Rule 3 / R10.6. This is what stops an unresolved version reaching production."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, version=UNPINNED)])
    assert exc.value.field == "version"


@settings(max_examples=50, deadline=None)
@given(entry=entries(), over=st.integers(min_value=1, max_value=40))
def test_an_overlong_purpose_is_rejected(entry, over):
    """Rule 3 / R1.2: purpose is capped at 120 characters."""
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, purpose="x" * (120 + over))])


@settings(max_examples=75, deadline=None)
@given(
    entry=entries(),
    field=st.sampled_from(["group", "tier", "overlap_group"]),
    bad=st.sampled_from(["nonsense", "Growth2", "", "native "]),
)
def test_a_value_outside_its_closed_set_is_rejected(entry, field, bad):
    """Rule 4 / R1.2, R13.5."""
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, **{field: bad})])


@settings(max_examples=75, deadline=None)
@given(
    entry=entries(tier="native"),
    field=st.sampled_from([
        "base_env", "probe_path_env", "default_probe_path", "probe_auth",
        "route", "route_min_role",
    ]),
)
def test_a_native_entry_missing_a_required_field_is_rejected(entry, field):
    """Rule 5 / R1.3."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, **{field: ""})])
    assert exc.value.key == entry.key


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="native"), wrong=st.sampled_from(["/admin/products/other", "/x", "/"]))
def test_a_native_route_must_match_its_key(entry, wrong):
    """Rule 5 / R3.3: the route is always /admin/products/<key>."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, route=wrong)])
    assert exc.value.field == "route"


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="native"), low=st.sampled_from(["viewer", "editor"]))
def test_a_native_route_role_below_admin_is_rejected(entry, low):
    """Rule 5. A role below the decorator floor could never be reached."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, route_min_role=low)])
    assert exc.value.field == "route_min_role"


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="native"))
def test_a_native_entry_needs_at_least_one_read_action(entry):
    """Rule 5 / R6.1: a product page needs something to render."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, read_actions=())])
    assert exc.value.field == "read_actions"


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="linked"))
def test_a_linked_entry_needs_a_handoff_path(entry):
    """Rule 6 / R1.4."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, handoff_path="")])
    assert exc.value.field == "handoff_path"


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="linked"))
def test_a_linked_entry_must_not_carry_a_route(entry):
    """Rule 6: Growth OS hands off rather than rendering, so a route is a contradiction."""
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, route="/admin/products/" + entry.key)])


@settings(max_examples=75, deadline=None)
@given(entry=entries(tier="native"))
def test_rule_seven_both_directions(entry):
    """Rule 7 / R1.4, R4.4, and the resolution of Open Question 2.

    An empty probe credential set is rejected under any real auth kind, and accepted exactly
    when the entry declares that its probe sends none. PostHog is the entry that exercises it.
    """
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, probe_secret_envs=(), probe_auth="bearer")])
    assert exc.value.field == "probe_secret_envs"

    allowed = dataclasses.replace(entry, probe_secret_envs=(), probe_auth="none")
    assert check([allowed])


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="native"), bad=st.sampled_from(["lower_case", "Has-Dash", "9START", "has space"]))
def test_a_malformed_env_name_is_rejected(entry, bad):
    """Rule 7: credential variable names are shouty constants."""
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, probe_secret_envs=(bad,))])


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="declared"), short=st.text(alphabet="ab", max_size=19))
def test_a_declared_entry_needs_a_real_backlog_reason(entry, short):
    """Rule 8 / R1.5: at least 20 characters, so the backlog says something."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, backlog_reason=short)])
    assert exc.value.field == "backlog_reason"


@settings(max_examples=75, deadline=None)
@given(
    entry=entries(tier="declared"),
    field=st.sampled_from(["base_env", "route", "handoff_path", "probe_path_env"]),
)
def test_a_declared_entry_must_carry_no_connection_fields(entry, field):
    """Rule 8 / R1.5: no link, no probe, no route."""
    with pytest.raises(RegistryError) as exc:
        check([dataclasses.replace(entry, **{field: "/x" if "path" in field or field == "route" else "X_ENV"})])
    assert exc.value.field == field


@settings(max_examples=50, deadline=None)
@given(entry=entries(tier="declared"))
def test_a_declared_entry_must_declare_no_credentials(entry):
    """Rule 8 / R1.5: a planned product holds no Service_Account name."""
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, probe_secret_envs=("X_TOKEN",))])
    with pytest.raises(RegistryError):
        check([dataclasses.replace(entry, action_secret_envs=("X_TOKEN",))])
