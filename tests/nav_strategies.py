"""Hypothesis strategies for sidebar properties P1, P2, P10 and P13.

Not a test module. build_nav does not validate its registry argument, so these build entries
directly rather than through validate_registry: the sidebar properties are about filtering and
ordering, and Property 4 already covers validation.
"""
from __future__ import annotations

from hypothesis import strategies as st

from growth_api.app.registry import GROUP_ORDER, RegistryEntry

ROLES = ("viewer", "editor", "admin", "owner")

#: Short, registry-shaped keys. Deliberately a small alphabet so collisions are reachable.
KEYS = st.from_regex(r"\A[a-z][a-z0-9_]{0,8}\Z")

#: Labels that exercise escaping: HTML metacharacters and non-ASCII alongside plain text.
LABELS = st.text(
    alphabet=st.sampled_from(list("abcXYZ 019") + ["<", ">", "&", chr(34), chr(39), chr(233), chr(8212)]),
    min_size=1,
    max_size=18,
)


@st.composite
def entries(draw, tier=None, group=None):
    """One RegistryEntry, valid enough for build_nav to sort and filter it."""
    key = draw(KEYS)
    label = draw(LABELS)
    chosen_tier = tier or draw(st.sampled_from(["native", "linked", "declared"]))
    chosen_group = group or draw(st.sampled_from(list(GROUP_ORDER)))
    common = {
        "key": key,
        "label": label,
        "group": chosen_group,
        "tier": chosen_tier,
        "overlap_group": "none",
        "version": "1.2.3",
        "vendored_dir": key + "-main",
        "purpose": "A product used in a sidebar property test.",
    }
    if chosen_tier == "native":
        return RegistryEntry(
            base_env=key.upper() + "_BASE_URL",
            probe_path_env=key.upper() + "_PROBE_PATH",
            default_probe_path="/health",
            probe_auth="bearer",
            probe_secret_envs=(key.upper() + "_TOKEN",),
            route="/admin/products/" + key,
            route_min_role="admin",
            read_actions=("list_things",),
            **common,
        )
    if chosen_tier == "linked":
        return RegistryEntry(
            base_env=key.upper() + "_BASE_URL",
            probe_path_env=key.upper() + "_PROBE_PATH",
            default_probe_path="/health",
            probe_auth="none",
            handoff_path="/",
            **common,
        )
    return RegistryEntry(
        backlog_reason="Recorded in the backlog and not yet onboarded.",
        **common,
    )


def registries(min_size=0, max_size=8):
    """A registry with distinct keys, since build_nav assumes the keys are already unique."""
    return st.lists(entries(), min_size=min_size, max_size=max_size).map(
        lambda es: tuple({e.key: e for e in es}.values())
    )
