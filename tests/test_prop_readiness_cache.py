"""Property 8: readiness staleness is bounded and the sidebar makes no network call.

Feature: unified-platform-integration
Property 8: Readiness staleness bounded and the sidebar makes no network call
Validates: Requirements 4.12, 4.13, 4.14, 2.9

The clock is injected, so the 60-second boundary is asserted exactly rather than waited for.
"""
from hypothesis import given, settings
from hypothesis import strategies as st

from growth_api.app import nav
from growth_api.app import readiness as R

KEY = "listmonk"


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def _install(clock):
    """Swap the clock and count probes. Returns a restore callable."""
    original_clock, original_probe = R._CLOCK, R._run_probe
    calls = []

    def counting(key):
        calls.append(key)
        return R.Readiness(
            key=key, state="connected", http_status=200, detail="stub", checked_at=clock(),
        )

    R._CLOCK = clock
    R._run_probe = counting
    R.clear()

    def restore():
        R._CLOCK, R._run_probe = original_clock, original_probe
        R.clear()

    return calls, restore


@settings(max_examples=100, deadline=None)
@given(gaps=st.lists(st.integers(min_value=0, max_value=300), min_size=1, max_size=12))
def test_at_most_one_probe_per_key_per_staleness_window(gaps):
    """R4.12 and R4.14: a read inside the window reuses the record; past it, re-probes once."""
    clock = _Clock()
    calls, restore = _install(clock)
    try:
        last_probe_at = None
        for gap in gaps:
            clock.t += gap
            before = len(calls)
            R.get_or_refresh(KEY)
            probed = len(calls) > before
            if last_probe_at is None:
                assert probed, "a cold cache must probe"
            elif clock.t - last_probe_at < R.STALENESS_BOUND:
                assert not probed, (clock.t, last_probe_at)
            else:
                assert probed, (clock.t, last_probe_at)
            if probed:
                last_probe_at = clock.t
    finally:
        restore()


def test_the_boundary_is_exactly_sixty_seconds():
    """Asserted at the boundary, not near it: 59 reuses, 60 re-probes."""
    clock = _Clock()
    calls, restore = _install(clock)
    try:
        R.get_or_refresh(KEY)
        assert len(calls) == 1
        clock.t += R.STALENESS_BOUND - 1
        R.get_or_refresh(KEY)
        assert len(calls) == 1, "59s must reuse"
        clock.t += 1
        R.get_or_refresh(KEY)
        assert len(calls) == 2, "60s must re-probe"
    finally:
        restore()


@settings(max_examples=60, deadline=None)
@given(times=st.integers(min_value=1, max_value=6))
def test_an_explicit_test_connection_always_probes(times):
    """R4.14: the Test connection control is not subject to the staleness bound."""
    clock = _Clock()
    calls, restore = _install(clock)
    try:
        for _ in range(times):
            R.refresh_one(KEY)
        assert len(calls) == times
    finally:
        restore()


@settings(max_examples=60, deadline=None)
@given(age=st.integers(min_value=0, max_value=300))
def test_the_served_age_is_whole_seconds_and_never_negative(age):
    """R4.13."""
    clock = _Clock()
    _calls, restore = _install(clock)
    try:
        R.refresh_one(KEY)
        clock.t += age
        record = R.get_cached(KEY)
        assert isinstance(record.age_seconds, int)
        assert record.age_seconds == age
        clock.t -= 10_000
        assert record.age_seconds >= 0, "a clock move back must not yield a negative age"
    finally:
        restore()


@settings(max_examples=60, deadline=None)
@given(role=st.sampled_from(["viewer", "editor", "admin", "owner"]), gap=st.integers(0, 400))
def test_the_sidebar_never_probes(role, gap):
    """R2.9. The sidebar renders on every page, so a probe here would be on every request."""
    clock = _Clock()
    calls, restore = _install(clock)
    try:
        clock.t += gap
        nav.build_nav(role, path="/admin", pending=0)
        assert calls == [], calls
    finally:
        restore()


def test_get_cached_on_a_cold_cache_returns_none_without_probing():
    """The miss path the sidebar relies on: unknown, not fetched."""
    clock = _Clock()
    calls, restore = _install(clock)
    try:
        assert R.get_cached(KEY) is None
        assert calls == []
    finally:
        restore()
