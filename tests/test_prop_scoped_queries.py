"""Property 22: every query Scoped_Accessor issues carries the resolved affiliate identifier.

Feature: saas-data-integration
Property 22: Every query Scoped_Accessor issues carries the resolved affiliate identifier
Validates: Requirements 15.2, 15.3

Re-asserting from outside what `_q` already asserts inside would only test the assertion. The
content of this property is the part `_q` cannot check about itself: that no read method
*bypasses* it. So every call is recorded at two levels -- the raw `db.q` that `scope` imported,
and `ScopedAccessor._q` -- and the two counts have to match. A method calling `q` directly would
appear in the raw log and not the gated one, which is precisely the defect that would leave a
creator-scoped read with no predicate and pass every other test in the suite.

The read methods are discovered by reflection rather than listed, so a method added later is
covered the day it appears. Their arguments are declared, and the declaration is checked against
the methods actually present: an unlisted method fails this test until it is listed, because an
unlisted method is an unchecked query path.

Two creators are planted and the accessor is built for one of them, so the assertions can be
positive as well as negative -- every query carries the identifier of the bound creator, and no
query carries the identifier of the other. With a single creator a read that hardcoded an
identifier would satisfy the positive half.

Needs a database.
"""
import os

import pytest
from hypothesis import HealthCheck, given, settings

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from growth_api.app import migrate, scope  # noqa: E402
from growth_api.app.scope import ScopedAccessor  # noqa: E402

from creator_planting import fixed_creator, plant  # noqa: E402
from saas_strategies import affiliate_world  # noqa: E402

#: Every public read on the accessor, discovered rather than listed. `scope` is a property and
#: `for_token` is the constructor, so neither is a read; everything else in the class body that
#: is callable is one.
READ_METHODS = frozenset(
    name for name, attr in vars(ScopedAccessor).items()
    if callable(attr) and not name.startswith("_") and name != "for_token"
)

#: What each read needs to be called with. Declared rather than inferred, and reconciled with
#: `READ_METHODS` below, so a read added to the accessor fails this test until its arguments are
#: given here. `payout_commissions` takes an identifier that matches nothing, which is the point:
#: the query still has to carry the affiliate predicate to return nothing safely.
ARGUMENTS = {
    "summary": (),
    "referred_accounts": (),
    "commissions": (),
    "payouts": (),
    "payout_commissions": (0,),
    "clicks_by_content": (),
}

assert set(ARGUMENTS) == set(READ_METHODS), (
    "ScopedAccessor reads not covered by this test: "
    + repr(sorted(READ_METHODS - set(ARGUMENTS)))
    + "; listed but absent: " + repr(sorted(set(ARGUMENTS) - READ_METHODS)))


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


def _record(accessor, name, args):
    """Run one read, returning what reached `db.q` and what went through the gate.

    Patched by hand with try/finally rather than through the monkeypatch fixture, because
    Hypothesis re-enters the test body per example while a function-scoped fixture is set up
    once -- so a fixture-based patch would be installed for the first example and absent for
    the rest.
    """
    raw = []
    gated = []
    real_q = scope.q
    real_gate = ScopedAccessor._q

    def recording_q(sql, params=None):
        raw.append((sql, params))
        return real_q(sql, params)

    def recording_gate(self, sql, params):
        gated.append((sql, params))
        return real_gate(self, sql, params)

    scope.q = recording_q
    ScopedAccessor._q = recording_gate
    try:
        getattr(accessor, name)(*args)
    finally:
        scope.q = real_q
        ScopedAccessor._q = real_gate
    return raw, gated


@settings(max_examples=15, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(world=affiliate_world(creators=(2, 2)))
def test_every_scoped_read_carries_the_bound_identifier_and_nothing_else(world):
    """Property 22."""
    first, second = world.creators
    accessor = ScopedAccessor.for_token(plant(first))
    other = ScopedAccessor.for_token(plant(second))
    assert accessor is not None and other is not None
    mine = accessor.scope.affiliate_id
    theirs = other.scope.affiliate_id
    assert mine != theirs

    for name in sorted(READ_METHODS):
        raw, gated = _record(accessor, name, ARGUMENTS[name])
        assert raw, (name, "issued no query at all")
        assert len(raw) == len(gated), (
            name, "a query reached the database without passing the gate", len(raw), len(gated))
        assert len(raw) == 1, (name, "a read is meant to issue exactly one query", len(raw))
        for sql, params in raw:
            values = tuple(params or ())
            assert mine in values, (name, "omits the bound identifier", sql[:80], values)
            assert theirs not in values, (name, "carries another identifier", sql[:80], values)
            assert "affiliate_id" in sql or "a.id" in sql, (name, "no predicate", sql[:80])


def test_the_gate_refuses_a_query_that_cannot_be_scoped():
    """R15.3 from the inside, on both halves of the gate, because each catches what the other
    misses: a query constraining some other creator, and one naming the column while never
    using the bound value."""
    accessor = ScopedAccessor.for_token(plant(fixed_creator("gate", 100_000)))
    mine = accessor.scope.affiliate_id

    with pytest.raises(AssertionError):
        accessor._q("SELECT 1 FROM commissions WHERE affiliate_id = 99999", ())

    with pytest.raises(AssertionError):
        accessor._q("SELECT count(*) FROM commissions", (mine,))
