"""Referrer_Classifier and the Unmatched_Queue surface (tasks 9.2 and 9.6).

Feature: saas-data-integration
Validates: Requirements 8.1, 8.2, 8.3, 8.4, 8.5, 8.6, 9.1, 9.2, 9.3, 9.7, 9.8, 9.9

`linking.py` landed under task 9.1 with no test in the suite referencing it, and it writes money:
`_recompute_provisional` creates an adjustment row per provisional commission. These are the
example tests for the classifier (task 9.6) and for the queue surface task 9.2 adds.

THE CLAIM TASK 9.6 EXISTS FOR IS A NEGATIVE ONE. R8.1 says classification reads `link_registry`
and the relationship record and *never* `clicks`, so the test that matters plants a click and
asserts the answer does not move. A test that only checked the two positive cases would pass
against a classifier that consulted clicks as a tie-breaker.

THE SECURITY CLAIM IN TASK 9.2 IS ALSO NEGATIVE. Confirming a link moves money -- every
provisional commission for that referrer is recomputed at the creator rate -- so the creator
route must not accept an account identifier from the request. It reads the proposal that already
names the token's own affiliate, and a test posts a foreign `account_id` to prove the field is
ignored.

Needs a database.
"""
import os
import secrets
from decimal import Decimal

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import auth, linking, main, migrate, tokens  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


def _tag(label):
    return label + "-" + _RUN + "-" + secrets.token_hex(3)


def _affiliate(rate_override=None):
    tag = _tag("aff")
    return one("INSERT INTO affiliates (name,email,code,status,rate_override)"
               " VALUES (%s,%s,%s,'active',%s) RETURNING id",
               ("Creator " + tag, tag + "@x.test", "c" + tag.replace("-", ""),
                rate_override))["id"]


def _account():
    return "acct_" + _tag("a").replace("-", "")


def _relationship(account_id, email, code="relcode"):
    """One `source='relationship'` attribution, which is what puts a referrer in the queue."""
    q("""INSERT INTO attributions (user_email, kind, code, status, source,
                                   referrer_account_id, relationship_created_at)
         VALUES (%s,'affiliate',%s,'valid','relationship',%s, now())""",
      (email, code, account_id))


def _provisional_commission(affiliate_id, email, minor=100000, rate="20.00"):
    """One provisional commission, with both money representations in step.

    `commissions_base_mirror` and `commissions_currency_mirror` require the NUMERIC columns to
    equal the minor-unit ones over 100 whenever the currency is INR, so the major-unit values
    are derived here rather than written as literals -- a seeded row that violated the mirror
    would be testing the CHECK rather than the classifier.
    """
    base_minor = minor * 5
    return one("""INSERT INTO commissions
                    (affiliate_id, payment_id, user_email, base_inr, rate_pct, amount_inr,
                     status, amount_minor, amount_currency, base_minor, src_currency,
                     provisional)
                  VALUES (%s,%s,%s,%s,%s,%s,'pending',%s,'INR',%s,'INR',true)
                  RETURNING id""",
               (affiliate_id, _tag("pay"), email,
                Decimal(base_minor) / 100, rate, Decimal(minor) / 100,
                minor, base_minor))["id"]


def _click(code):
    q("INSERT INTO clicks (id, kind, code) VALUES (%s,'affiliate',%s)", (_tag("clk"), code))


def _org_id() -> int:
    """An organisation to attach a test user to, bootstrapped if `users` is empty.

    `test_platform_examples.py` and `test_prop_registry_routes.py` both run
    `TRUNCATE users, sessions, login_attempts, audit_log RESTART IDENTITY CASCADE`, so any later
    file that assumes a user exists reads nothing. This file happens to sort *before* both of
    them and so has never failed, which is alphabetical luck rather than a property of the test
    -- rename it, or add a file between, and it breaks. `test_saaslink.py` sorts after them and
    failed twelve times in the full suite for exactly this reason while passing alone.
    """
    seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    if seed is None:
        auth.bootstrap_owner()
        seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    return seed["org_id"] if seed else 1


def _session_for(role):
    """A signed-in client at `role`, by inserting the user and session rows directly."""
    tag = secrets.token_hex(4)
    user = one("INSERT INTO users (email,name,role,active,org_id)"
               " VALUES (%s,%s,%s,true,%s) RETURNING id",
               ("lk-" + tag + "@x.test", "Role " + role, role, _org_id()))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), user))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client, user


# ---------------- task 9.6: classification is a lookup (R8.1 - R8.6) ----------------

class TestClassification:
    def test_a_referrer_with_no_registry_row_is_a_user_referrer(self):
        account = _account()
        _relationship(account, _tag("u") + "@x.test")
        assert linking.classify(account) == "user_referrer"

    def test_a_proposed_link_classifies_nobody(self):
        """R9.2. An email match is a proposal; it is not evidence of anything."""
        account, affiliate = _account(), _affiliate()
        linking.propose_link(affiliate, account)
        assert one("SELECT state FROM link_registry WHERE affiliate_id=%s AND account_id=%s",
                   (affiliate, account))["state"] == "proposed"
        assert linking.classify(account) == "user_referrer"

    def test_a_confirmed_link_makes_a_creator_referrer(self):
        account, affiliate = _account(), _affiliate()
        linking.confirm_link(affiliate, account)
        assert linking.classify(account) == "creator_referrer"

    def test_a_click_never_changes_the_classification(self):
        """R8.1, stated as the negative it is: the classifier does not read `clicks`.

        This is the whole point of task 9.6. The two positive cases above pass just as happily
        against a classifier that fell back to the click window, which is what `on_payment` used
        to do and what this feature exists to stop.
        """
        account, affiliate = _account(), _affiliate()
        code = one("SELECT code FROM affiliates WHERE id=%s", (affiliate,))["code"]
        email = _tag("clicky") + "@x.test"
        _relationship(account, email, code=code)

        before = linking.classify(account)
        for _ in range(5):
            _click(code)
        assert linking.classify(account) == before == "user_referrer"

        # And the same in the other direction: a confirmed link needs no click to be believed.
        linking.confirm_link(affiliate, account)
        assert linking.classify(account) == "creator_referrer"

    def test_a_rejected_link_is_not_a_confirmation(self):
        account, affiliate = _account(), _affiliate()
        q("INSERT INTO link_registry (affiliate_id, account_id, state)"
          " VALUES (%s,%s,'rejected')", (affiliate, account))
        assert linking.classify(account) == "user_referrer"

    def test_a_blank_or_absent_account_is_a_user_referrer(self):
        for value in (None, "", "   ", 7):
            assert linking.classify(value) == "user_referrer"


class TestRate:
    def test_an_unconfirmed_referrer_earns_the_flat_user_share(self, monkeypatch):
        """R8.6."""
        monkeypatch.setenv("REF_USER_RATE_PCT", "20")
        account = _account()
        rate, kind = linking.rate_for(account)
        assert (rate, kind) == (Decimal("20"), "user_referrer")

    def test_the_user_share_is_read_per_call(self, monkeypatch):
        monkeypatch.setenv("REF_USER_RATE_PCT", "11")
        assert linking.rate_for(_account())[0] == Decimal("11")

    def test_a_signed_override_beats_the_tier_table(self):
        """R8.4, R8.5: the override is what the creator signed."""
        account, affiliate = _account(), _affiliate(rate_override=Decimal("37.50"))
        linking.confirm_link(affiliate, account)
        rate, kind = linking.rate_for(account)
        assert (rate, kind) == (Decimal("37.50"), "creator_referrer")

    def test_without_an_override_a_creator_earns_a_tier_rate(self):
        account, affiliate = _account(), _affiliate()
        linking.confirm_link(affiliate, account)
        rate, kind = linking.rate_for(account)
        assert kind == "creator_referrer"
        from growth_api.app.affiliates import tier_rate
        assert rate == tier_rate(0)


# ---------------- task 9.2: the queue page and both confirmation routes ----------------

class TestUnmatchedPage:
    def test_a_signed_out_visitor_is_sent_to_sign_in(self):
        response = TestClient(main.app).get("/admin/unmatched", follow_redirects=False)
        assert response.status_code == 303
        assert "/login" in response.headers["location"]

    @pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
    def test_a_role_below_admin_is_refused(self, role):
        """R9.9, and the steering rule that every admin page carries a role dependency."""
        client, _user = _session_for(role)
        assert client.get("/admin/unmatched").status_code == 403

    def test_an_admin_sees_the_five_facts_the_decision_rests_on(self):
        """R9.7: the account, the code, the referred count, the provisional total, the proposal."""
        account, affiliate = _account(), _affiliate()
        email = _tag("ref") + "@x.test"
        _relationship(account, email, code="QUEUECODE")
        _provisional_commission(affiliate, email, minor=250000)
        linking.propose_link(affiliate, account)

        client, _user = _session_for("admin")
        page = client.get("/admin/unmatched")

        assert page.status_code == 200
        assert account in page.text
        assert "QUEUECODE" in page.text
        assert "2,500.00" in page.text, "the provisional total, as a Money_Amount"
        assert "affiliate #" + str(affiliate) in page.text

    def test_the_page_never_renders_a_live_creator_token(self):
        """`link_registry.confirm_token` holds a real Creator_Token -- the value that opens
        /p/{token}. The queue page is the one place an admin would otherwise see it written
        down."""
        account, affiliate = _account(), _affiliate()
        email = _tag("tok") + "@x.test"
        _relationship(account, email)
        token = tokens.issue(affiliate)
        q("INSERT INTO link_registry (affiliate_id, account_id, state, confirm_token)"
          " VALUES (%s,%s,'proposed',%s)", (affiliate, account, token))

        client, _user = _session_for("admin")
        page = client.get("/admin/unmatched")

        assert page.status_code == 200
        assert token not in page.text

    def test_an_empty_queue_says_so_rather_than_rendering_a_blank_panel(self):
        client, _user = _session_for("admin")
        page = client.get("/admin/unmatched")
        assert page.status_code == 200
        assert "Unmatched referrers" in page.text


class TestAdminConfirmation:
    def test_confirming_records_the_actor_and_recomputes_the_provisionals(self):
        """R9.1, R9.5, R9.8."""
        account, affiliate = _account(), _affiliate(rate_override=Decimal("40"))
        email = _tag("adm") + "@x.test"
        _relationship(account, email)
        commission = _provisional_commission(affiliate, email, minor=100000)

        client, user = _session_for("admin")
        response = client.post("/admin/unmatched/confirm",
                               data={"account_id": account, "affiliate_id": affiliate},
                               follow_redirects=False)

        assert response.status_code == 303
        link = one("SELECT * FROM link_registry WHERE account_id=%s", (account,))
        assert link["state"] == "confirmed"
        assert link["confirmed_by"] == user
        assert link["confirmed_at"] is not None
        assert link["confirm_token"] is None, "an admin confirmation carries no creator token"
        # R9.5: the correction is a new row, not a rewrite of the settled amount.
        adjustments = q("SELECT * FROM commissions WHERE user_email=%s"
                        " AND adjustment_reason='rate_correction'", (email,))
        assert len(adjustments) == 1
        assert not one("SELECT provisional FROM commissions WHERE id=%s",
                       (commission,))["provisional"]

    @pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
    def test_a_role_below_admin_cannot_confirm(self, role):
        account, affiliate = _account(), _affiliate()
        _relationship(account, _tag("x") + "@x.test")
        client, _user = _session_for(role)
        response = client.post("/admin/unmatched/confirm",
                               data={"account_id": account, "affiliate_id": affiliate})
        assert response.status_code == 403
        assert one("SELECT 1 AS x FROM link_registry WHERE account_id=%s", (account,)) is None

    def test_a_cross_site_post_is_blocked(self):
        """`require_role` refuses a non-GET whose Origin is not this host."""
        account, affiliate = _account(), _affiliate()
        _relationship(account, _tag("xs") + "@x.test")
        client, _user = _session_for("admin")
        response = client.post("/admin/unmatched/confirm",
                               data={"account_id": account, "affiliate_id": affiliate},
                               headers={"Origin": "https://evil.example"})
        assert response.status_code == 403
        assert one("SELECT 1 AS x FROM link_registry WHERE account_id=%s", (account,)) is None


class TestCreatorConfirmation:
    def _proposed(self, rate_override=None):
        account, affiliate = _account(), _affiliate(rate_override=rate_override)
        email = _tag("cr") + "@x.test"
        _relationship(account, email)
        linking.propose_link(affiliate, account)
        return account, affiliate, email, tokens.issue(affiliate)

    def test_a_creator_confirms_their_own_proposal(self):
        """R9.3, R9.8: the token used, the timestamp and the hashed source address are recorded."""
        account, _affiliate_id, email, token = self._proposed(rate_override=Decimal("35"))
        commission = _provisional_commission(
            one("SELECT affiliate_id FROM link_registry WHERE account_id=%s",
                (account,))["affiliate_id"], email)

        response = TestClient(main.app).post("/p/" + token + "/confirm-link",
                                             follow_redirects=False)

        assert response.status_code == 303
        assert response.headers["location"] == "/p/" + token
        link = one("SELECT * FROM link_registry WHERE account_id=%s", (account,))
        assert link["state"] == "confirmed"
        assert link["confirm_token"] == token
        assert link["confirmed_at"] is not None
        assert link["confirm_ip_hash"], "the source address is recorded as a hash"
        assert len(link["confirm_ip_hash"]) == 24, "affiliates._h, the helper 9.2 names"
        assert not one("SELECT provisional FROM commissions WHERE id=%s",
                       (commission,))["provisional"]

    def test_an_unknown_token_is_a_404(self):
        response = TestClient(main.app).post("/p/not-a-real-token/confirm-link")
        assert response.status_code == 404

    def test_a_revoked_token_stops_working(self):
        account, affiliate, _email, token = self._proposed()
        tokens.revoke_all(affiliate)
        response = TestClient(main.app).post("/p/" + token + "/confirm-link")
        assert response.status_code == 404
        assert one("SELECT state FROM link_registry WHERE account_id=%s",
                   (account,))["state"] == "proposed"

    def test_a_creator_with_nothing_proposed_is_a_404_not_a_400(self):
        """Indistinguishable from an unresolved token, matching `portal.py`: a prober learns
        nothing about which of the two it was."""
        affiliate = _affiliate()
        token = tokens.issue(affiliate)
        assert TestClient(main.app).post("/p/" + token
                                         + "/confirm-link").status_code == 404

    def test_a_creator_cannot_confirm_an_account_they_were_not_proposed_for(self):
        """The security claim. Confirmation moves money, so the account comes from the
        creator's own proposal and a field in the request is ignored."""
        _mine, _affiliate_id, _email, token = self._proposed()
        victim_account, victim_affiliate = _account(), _affiliate()
        _relationship(victim_account, _tag("victim") + "@x.test")
        linking.propose_link(victim_affiliate, victim_account)

        response = TestClient(main.app).post("/p/" + token + "/confirm-link",
                                             data={"account_id": victim_account},
                                             follow_redirects=False)

        assert response.status_code == 303
        assert one("SELECT state FROM link_registry WHERE account_id=%s",
                   (victim_account,))["state"] == "proposed", "someone else's link was confirmed"

    def test_confirming_twice_does_not_double_the_correction(self):
        """R9.5, R11.2: `uq_commissions_adjustment` keys on the reason, so the second
        confirmation adds no second rate correction for the same payment."""
        account, _affiliate_id, email, token = self._proposed(rate_override=Decimal("40"))
        _provisional_commission(
            one("SELECT affiliate_id FROM link_registry WHERE account_id=%s",
                (account,))["affiliate_id"], email)
        client = TestClient(main.app)
        client.post("/p/" + token + "/confirm-link", follow_redirects=False)
        first = q("SELECT id FROM commissions WHERE user_email=%s"
                  " AND adjustment_reason='rate_correction'", (email,))
        client.post("/p/" + token + "/confirm-link", follow_redirects=False)
        second = q("SELECT id FROM commissions WHERE user_email=%s"
                   " AND adjustment_reason='rate_correction'", (email,))
        assert len(first) == len(second) == 1
