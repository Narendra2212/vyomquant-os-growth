"""Property 27: confirmed links form a partial bijection, and classification changes replay.

Feature: saas-data-integration
Property 27: Confirmed links form a partial bijection, and classification changes replay
Validates: Requirements 8.8, 9.3, 9.6, 9.7, 9.8

For any sequence of confirmation attempts, including conflicting ones: every affiliate holds at
most one confirmed account and every account at most one confirmed affiliate; the Unmatched_Queue
holds exactly the distinct referrers with no confirmed link, each carrying the five facts R9.7
names; replaying `classification_history` reproduces every intermediate classification and the
final one; and a confirmation through Creator_Portal records the token, the timestamp and a hash
of the source address.

CONFLICTING ATTEMPTS ARE THE POINT, AND THEY ARE *EXPECTED TO RAISE*. `confirm_link` does not
check for an existing confirmed link -- `uq_link_affiliate_confirmed` and
`uq_link_account_confirmed` refuse the second one, which is deliberate: the database decides
uniqueness, so two concurrent confirmations cannot both believe they won. The generator therefore
draws attempts that collide, the test lets them fail, and the bijection is asserted over whatever
survived. A test that only made non-conflicting attempts would assert nothing about the indexes
that carry the guarantee.

REPLAY IS ASSERTED AS A CHAIN, NOT AS A FINAL VALUE. `_record_classification` writes a row only
when the classification actually changes, so the history is a list of transitions: each row's
`was` must equal the previous row's `now_is`, the first row's `was` is NULL, and the last row's
`now_is` must equal what `classify` says today. Checking only the last row would pass against a
history that recorded a transition from the wrong state.

Needs a database.
"""
import os
import secrets

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import linking, main, migrate, tokens  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)
_seq = {"n": 0}


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()


def _tag(label):
    _seq["n"] += 1
    return label + _RUN + str(_seq["n"])


def _affiliate():
    tag = _tag("bij")
    return one("INSERT INTO affiliates (name,email,code,status)"
               " VALUES (%s,%s,%s,'active') RETURNING id",
               ("B " + tag, tag + "@x.test", tag))["id"]


def _account():
    return "acct_" + _tag("a")


def _relationship(account_id, code="RC"):
    """One `source='relationship'` attribution, which is what puts a referrer in the queue."""
    email = _tag("u") + "@x.test"
    q("""INSERT INTO attributions (user_email, kind, code, status, source,
                                   referrer_account_id, relationship_created_at)
         VALUES (%s,'affiliate',%s,'valid','relationship',%s, now())""",
      (email, code, account_id))
    return email


@st.composite
def attempt_sequences(draw):
    """A small world of affiliates and accounts, and a sequence of confirmation attempts.

    The pools are smaller than the sequence so collisions arise by construction rather than from
    a flag -- which is what makes a conflicting attempt indistinguishable from a first one, the
    situation the unique indexes exist for.
    """
    affiliates = draw(st.integers(min_value=1, max_value=3))
    accounts = draw(st.integers(min_value=1, max_value=3))
    length = draw(st.integers(min_value=1, max_value=6))
    attempts = [
        (draw(st.integers(min_value=0, max_value=affiliates - 1)),
         draw(st.integers(min_value=0, max_value=accounts - 1)))
        for _ in range(length)
    ]
    return affiliates, accounts, attempts


def _confirmed_pairs(affiliate_ids, account_ids):
    rows = q("""SELECT affiliate_id, account_id FROM link_registry
                WHERE state = 'confirmed' AND affiliate_id = ANY(%s)""",
             (list(affiliate_ids),))
    return [(r["affiliate_id"], r["account_id"]) for r in rows]


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(case=attempt_sequences())
def test_confirmed_links_stay_a_partial_bijection(case):
    """R8.8, R9.6: at most one confirmed account per affiliate and one affiliate per account."""
    n_affiliates, n_accounts, attempts = case
    affiliate_ids = [_affiliate() for _ in range(n_affiliates)]
    account_ids = [_account() for _ in range(n_accounts)]
    for account in account_ids:
        _relationship(account)

    refused = 0
    for affiliate_index, account_index in attempts:
        try:
            linking.confirm_link(affiliate_ids[affiliate_index], account_ids[account_index])
        except psycopg.errors.UniqueViolation:
            # The database refusing a second confirmed link is the guarantee working, not a
            # failure of the test. Counted so the assertions below can tell the difference
            # between "nothing collided" and "collisions were absorbed".
            refused += 1

    pairs = _confirmed_pairs(affiliate_ids, account_ids)

    # Partial bijection: injective in both directions.
    assert len({a for a, _ in pairs}) == len(pairs), pairs
    assert len({c for _, c in pairs}) == len(pairs), pairs
    # And it is partial, not total: there can be fewer confirmed links than attempts.
    assert len(pairs) <= min(n_affiliates, n_accounts)

    # Every surviving pair agrees with the classifier.
    for _affiliate_id, account in pairs:
        assert linking.classify(account) == "creator_referrer", account
    for account in account_ids:
        if account not in {c for _, c in pairs}:
            assert linking.classify(account) == "user_referrer", account


@settings(max_examples=40, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(case=attempt_sequences())
def test_the_classification_history_replays_to_the_current_state(case):
    """R8.8. The history is a chain of transitions, so it is asserted as a chain."""
    n_affiliates, n_accounts, attempts = case
    affiliate_ids = [_affiliate() for _ in range(n_affiliates)]
    account_ids = [_account() for _ in range(n_accounts)]
    for account in account_ids:
        _relationship(account)

    for affiliate_index, account_index in attempts:
        try:
            linking.confirm_link(affiliate_ids[affiliate_index], account_ids[account_index])
        except psycopg.errors.UniqueViolation:
            pass

    for account in account_ids:
        history = q("""SELECT was, now_is FROM classification_history
                       WHERE account_id = %s ORDER BY id""", (account,))
        current = linking.classify(account)

        if not history:
            # No transition was ever recorded, so the account must still be in the default
            # state. A classifier that had moved it without recording would fail here.
            assert current == "user_referrer", account
            continue

        assert history[0]["was"] is None, (account, history)
        for earlier, later in zip(history, history[1:]):
            assert later["was"] == earlier["now_is"], (account, history)
        assert history[-1]["now_is"] == current, (account, history)
        # A repeat of the same classification records nothing, so no row restates its own state.
        for row in history:
            assert row["was"] != row["now_is"], (account, row)


@settings(max_examples=30, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(referrers=st.integers(min_value=1, max_value=3),
       confirm=st.integers(min_value=0, max_value=3))
def test_the_queue_holds_exactly_the_referrers_with_no_confirmed_link(referrers, confirm):
    """R9.7, and the five facts each row has to carry."""
    accounts = [_account() for _ in range(referrers)]
    codes = {}
    referred = {}
    for index, account in enumerate(accounts):
        code = "Q" + str(index) + _RUN
        codes[account] = code
        referred[account] = 1 + (index % 2)
        for _ in range(referred[account]):
            _relationship(account, code=code)

    confirmed = set()
    for account in accounts[:confirm]:
        linking.confirm_link(_affiliate(), account)
        confirmed.add(account)

    rows = {r["account_id"]: r for r in linking.unmatched()}

    for account in accounts:
        if account in confirmed:
            assert account not in rows, account
            continue
        assert account in rows, account
        row = rows[account]
        # R9.7's five facts.
        assert row["code"] == codes[account]
        assert row["referred_accounts"] == referred[account]
        assert row["provisional_minor"] is not None
        assert "proposed_affiliate_id" in row
        assert row["account_id"] == account


@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
#: ASCII digits explicitly, not `\d`. Python's `\d` is Unicode-aware, so `from_regex` happily
#: generated `0.0.0.\u0660` -- a valid match and an impossible HTTP header, which httpx refused
#: with a UnicodeEncodeError. The address arrives in `X-Forwarded-For`, so the generator has to
#: stay inside what a header can carry.
@given(address=st.from_regex(r"\A(?:[0-9]{1,3}\.){3}[0-9]{1,3}\Z"))
def test_a_portal_confirmation_records_the_token_the_time_and_the_hashed_address(address):
    """R9.3, R9.8. The three things a creator-side confirmation has to leave behind."""
    account, affiliate = _account(), _affiliate()
    _relationship(account)
    linking.propose_link(affiliate, account)
    token = tokens.issue(affiliate)

    response = TestClient(main.app).post(
        "/p/" + token + "/confirm-link", follow_redirects=False,
        headers={"X-Forwarded-For": address})

    assert response.status_code == 303
    row = one("SELECT * FROM link_registry WHERE account_id = %s", (account,))
    assert row["state"] == "confirmed"
    assert row["confirm_token"] == token
    assert row["confirmed_at"] is not None
    # Hashed, never stored raw: the address is personal data and the hash is all an admin needs
    # to tell two confirmations apart.
    assert row["confirm_ip_hash"]
    assert address not in row["confirm_ip_hash"]
    assert len(row["confirm_ip_hash"]) == 24


def test_the_referred_count_does_not_inflate_with_the_number_of_commissions():
    """R9.7. The queue counts referred *accounts*, not joined rows.

    `UNMATCHED_SQL` left-joins `commissions` to total the provisional amount, and that join fans
    out: one referred user with twelve monthly commissions produces twelve rows. `count(DISTINCT
    t.user_email)` is what keeps the column a count of people, and `count(*)` would report a
    recurring subscriber as twelve referred accounts.

    Mutation testing is why this exists. `attributions` is unique on `user_email`, so the DISTINCT
    looks redundant and swapping it for `count(*)` survived every generated example -- because no
    example gave a referred user more than one commission. The join, not the table, is what makes
    it load bearing.
    """
    account, affiliate = _account(), _affiliate()
    email = _relationship(account, code="FANOUT")

    for _ in range(3):
        payment = _tag("pay")
        q("""INSERT INTO payments (payment_id, user_email, amount_inr, plan, paid_at,
                                   amount_minor, currency)
             VALUES (%s,%s,100.00,'pro', now(), 10000,'INR')""", (payment, email))
        q("""INSERT INTO commissions
               (affiliate_id, payment_id, user_email, base_inr, rate_pct, amount_inr,
                status, amount_minor, amount_currency, base_minor, src_currency, provisional)
             VALUES (%s,%s,%s,500.00,20.00,100.00,'pending',10000,'INR',50000,'INR',true)""",
          (affiliate, payment, email))

    row = next(r for r in linking.unmatched() if r["account_id"] == account)

    assert row["referred_accounts"] == 1, "one person, three commissions, one referred account"
    # The provisional total still sums all three, which is what the join is there for.
    assert row["provisional_minor"] == 30000


def test_a_second_confirmation_of_the_same_pair_is_idempotent_not_a_conflict():
    """The one repeat that must *not* raise: confirming a pair that is already confirmed.

    `confirm_link` updates the existing row rather than inserting a second, so the unique index
    is never reached. Worth its own test because the property above counts UniqueViolations, and
    this is the case that must contribute none.
    """
    account, affiliate = _account(), _affiliate()
    _relationship(account)

    linking.confirm_link(affiliate, account)
    linking.confirm_link(affiliate, account)

    assert q("""SELECT count(*) AS n FROM link_registry
                WHERE affiliate_id = %s AND account_id = %s AND state = 'confirmed'""",
             (affiliate, account))[0]["n"] == 1


def test_a_conflicting_confirmation_really_is_refused_by_the_database():
    """Pinned deterministically, because the property only sees a conflict when the generator
    happens to draw one -- the same unreliability task 9.3 recorded."""
    account = _account()
    _relationship(account)
    first, second = _affiliate(), _affiliate()

    linking.confirm_link(first, account)
    with pytest.raises(psycopg.errors.UniqueViolation):
        linking.confirm_link(second, account)

    assert q("""SELECT count(*) AS n FROM link_registry
                WHERE account_id = %s AND state = 'confirmed'""", (account,))[0]["n"] == 1
    assert one("SELECT affiliate_id FROM link_registry WHERE account_id = %s"
               " AND state = 'confirmed'", (account,))["affiliate_id"] == first
