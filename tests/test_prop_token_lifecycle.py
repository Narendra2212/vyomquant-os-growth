"""Property 23: exactly one Creator_Token is active, at every point in any lifecycle.

Feature: saas-data-integration
Property 23: For any sequence of issue, rotate, revoke and status changes, an affiliate holds
at most one unrevoked Creator_Token; `affiliates.token` names that token or is NULL; the live
token resolves; and every token ever superseded or revoked does not.
Validates: Requirements 16.1, 16.3, 16.4, 16.5, 16.6, 16.7

The count is enforced by `uq_creator_tokens_active`, a partial unique index, rather than by
Python -- so what this test is really about is the *operations* respecting it under arbitrary
ordering, which is where a dropped revoke would surface.

The mirror half matters as much as the count. `/contract/{token}` and the payout statement
email both build links from `affiliates.token`, so a mirror naming a revoked token is a live
link to a dead portal, and a mirror naming nothing is a creator locked out of their own
earnings. Both are checked after every single operation rather than at the end.
"""
import secrets

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from growth_api.app import affiliates, migrate, tokens
from growth_api.app.db import one, q

#: Every status the affiliates CHECK admits, so the sequence reaches both sides of R16.7:
#: the three that keep a token and the two that revoke every one.
STATUSES = ("invited", "active", "paused", "terminated", "declined")

#: One operation. `issue` and `rotate` appear twice so a generated sequence spends more of
#: its length in states that have a token to lose, rather than revoking an empty set.
OPS = st.one_of(
    st.just(("issue",)), st.just(("issue",)),
    st.just(("rotate",)), st.just(("rotate",)),
    st.just(("revoke_all",)),
    st.tuples(st.just("status"), st.sampled_from(STATUSES)),
)

#: Unique per run, not per process: a counter alone collides with rows this file left
#: behind on its last run, so the test would only pass against a fresh database.
_RUN = secrets.token_hex(4)


@pytest.fixture(scope="module")
def schema():
    """One application is enough to have `creator_tokens` to write to."""
    migrate.run()


def fresh_affiliate() -> int:
    """A new active affiliate with no token yet. Unique per call, so examples cannot
    interfere with one another through the `affiliates` unique constraints."""
    n = _RUN + secrets.token_hex(3)
    return one("INSERT INTO affiliates (name,email,code,status)"
               " VALUES (%s,%s,%s,'active') RETURNING id",
               ("P23 " + str(n), "p23-" + str(n) + "@x.test", "p23c" + str(n)))["id"]


def assert_invariant(aff_id: int, seen: set, where: str) -> str | None:
    """The whole property, asserted at one point in a lifecycle. Returns the live token."""
    rows = q("SELECT token FROM creator_tokens WHERE affiliate_id=%s"
             " AND revoked_at IS NULL", (aff_id,))
    assert len(rows) <= 1, (where, "two live tokens", rows)
    live = rows[0]["token"] if rows else None
    mirror = one("SELECT token FROM affiliates WHERE id=%s", (aff_id,))["token"]
    assert mirror == live, (where, "mirror disagrees", mirror, live)
    if live is not None:
        got = tokens.resolve(live)
        assert got is not None and got["id"] == aff_id, (where, "live token does not resolve")
    for dead in seen - {live}:
        assert tokens.resolve(dead) is None, (where, "a superseded token still resolves")
    return live


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops=st.lists(OPS, min_size=1, max_size=8))
def test_exactly_one_creator_token_is_active_at_every_point(schema, ops):
    """Property 23. Checked after every operation, not only at the end: a sequence that ends
    correctly having passed through a two-token state would still have handed out a token
    nobody could revoke."""
    aff_id = fresh_affiliate()
    seen: set = set()
    assert_invariant(aff_id, seen, "start")
    for i, op in enumerate(ops):
        if op[0] == "issue":
            seen.add(tokens.issue(aff_id))
        elif op[0] == "rotate":
            seen.add(tokens.rotate(aff_id))
        elif op[0] == "revoke_all":
            tokens.revoke_all(aff_id)
        else:
            affiliates.set_status(aff_id, op[1])
        assert_invariant(aff_id, seen, "after " + str(i) + " " + repr(op))


def test_a_token_has_no_calendar_expiry(schema):
    """R16.5. A creator keeps access to earnings statements for as long as they hold a
    programme relationship, so age alone must not close the portal. Asserted by ageing the
    row rather than by reading `resolve` -- a time predicate added later would pass review
    and fail here."""
    aff_id = fresh_affiliate()
    token = tokens.issue(aff_id)
    q("UPDATE creator_tokens SET issued_at = now() - interval '5 years'"
      " WHERE token=%s", (token,))
    assert tokens.resolve(token) is not None

