"""The PAN indicator and payout method admin form (task 13.2).

Feature: saas-data-integration
Validates: Requirements 21.7, 21.8

`affiliates.pan_provided` and `affiliates.payout_method` have existed since migration `002` and
have been displayed on `/admin/payouts` all along, with nothing anywhere able to set them. A
creator could sit at "method? · PAN ✗" permanently, and Section 194H deduction precedes a first
payout, so that gap blocked the first payout rather than merely looking untidy.

TWO CLAIMS ARE ABOUT WHAT IS *NOT* STORED, AND THOSE ARE THE ONES WORTH TESTING.

R21.8 says Growth_OS sources the PAN indicator from its own admin area and sources no PAN value
from SaaS_Platform. The other half of that promise is that no PAN value is stored here either:
`pan_provided` is a boolean, Section 194H needs to know whether a PAN was collected rather than
what it is, and the form deliberately offers no field to type one into. A test asserts the rendered
page contains no PAN input, because the failure mode is somebody adding one in good faith.

`payout_method` is checked against a closed list rather than stored as typed. `002` documents the
values as "'UPI' / 'bank' (collect details out of band)", and a free-text field next to the word
"payout" is exactly where an account number or a UPI handle gets pasted. The allow-list means the
worst a mistyped value can do is be refused.

Needs a database.
"""
import os
import secrets

import pytest

os.environ.setdefault("GROWTH_API_KEY", "k")
os.environ.setdefault("ADMIN_PASSWORD", "p")
os.environ.setdefault("ADMIN_USER", "admin")
os.environ.setdefault("PRODUCT_WEBHOOK_SECRET", "s")
os.environ.setdefault("SMTP_FROM", "n@vyomquant.in")

from fastapi.testclient import TestClient  # noqa: E402

from growth_api.app import affiliates, auth, main, migrate  # noqa: E402
from growth_api.app.db import one, q  # noqa: E402

_RUN = secrets.token_hex(4)
_seq = {"n": 0}

PATH = "/admin/affiliates/{0}/payout-details"


@pytest.fixture(scope="module", autouse=True)
def schema():
    migrate.run()
    auth.bootstrap_owner()


def _tag(label):
    _seq["n"] += 1
    return label + _RUN + str(_seq["n"])


def _affiliate(status="active", method=None, pan=False):
    tag = _tag("pd")
    return one("""INSERT INTO affiliates (name,email,code,status,payout_method,pan_provided)
                  VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
               ("P " + tag, tag + "@x.test", tag, status, method, pan))["id"]


def _org_id():
    seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    if seed is None:
        auth.bootstrap_owner()
        seed = one("SELECT org_id FROM users WHERE org_id IS NOT NULL ORDER BY id LIMIT 1")
    return seed["org_id"] if seed else 1


def _session(role):
    tag = secrets.token_hex(4)
    uid = one("INSERT INTO users (email,name,role,active,org_id)"
              " VALUES (%s,%s,%s,true,%s) RETURNING id",
              ("pd-" + tag + "@x.test", "Role " + role, role, _org_id()))["id"]
    token = secrets.token_urlsafe(32)
    q("INSERT INTO sessions (token_hash,user_id,expires_at)"
      " VALUES (%s,%s, now() + interval '1 day')", (auth._h(token), uid))
    client = TestClient(main.app)
    client.cookies.set(auth.SESSION_COOKIE, token)
    return client, uid


def _details(affiliate_id):
    return one("SELECT payout_method, pan_provided FROM affiliates WHERE id=%s",
               (affiliate_id,))


# ---------------- authorisation ----------------

def test_a_signed_out_request_is_refused(self=None):
    affiliate = _affiliate()
    response = TestClient(main.app).post(PATH.format(affiliate),
                                         data={"payout_method": "UPI"})
    assert response.status_code == 401
    assert _details(affiliate)["payout_method"] is None


@pytest.mark.parametrize("role", ["viewer", "editor", "manager"])
def test_a_role_below_admin_cannot_set_payout_details(role):
    """A PAN indicator decides whether tax is deducted, so it is an admin decision."""
    affiliate = _affiliate()
    client, _uid = _session(role)
    response = client.post(PATH.format(affiliate), data={"payout_method": "UPI",
                                                         "pan_provided": "on"})
    assert response.status_code == 403
    assert _details(affiliate) == {"payout_method": None, "pan_provided": False}


def test_a_cross_site_post_is_blocked():
    affiliate = _affiliate()
    client, _uid = _session("admin")
    response = client.post(PATH.format(affiliate),
                           data={"payout_method": "UPI", "pan_provided": "on"},
                           headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert _details(affiliate)["payout_method"] is None


# ---------------- the happy path ----------------

@pytest.mark.parametrize("method", list(affiliates.PAYOUT_METHODS))
def test_an_admin_records_the_method_and_the_pan_indicator(method):
    affiliate = _affiliate()
    client, uid = _session("admin")

    response = client.post(PATH.format(affiliate),
                           data={"payout_method": method, "pan_provided": "on"},
                           follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/payouts"
    assert _details(affiliate) == {"payout_method": method, "pan_provided": True}
    # Who set it is part of the record: a CA asking why tax was not deducted gets an answer.
    audit = one("""SELECT user_id, detail FROM audit_log WHERE action='payout_details_set'
                   AND target=%s ORDER BY id DESC LIMIT 1""", ("affiliate #" + str(affiliate),))
    assert audit is not None
    assert audit["user_id"] == uid
    assert method in audit["detail"]


def test_an_unchecked_box_records_a_deliberate_no():
    """An unchecked checkbox is not submitted at all, so absence has to mean False rather than
    "leave it alone" -- otherwise a PAN indicator could never be withdrawn once set."""
    affiliate = _affiliate(method="UPI", pan=True)
    client, _uid = _session("admin")

    client.post(PATH.format(affiliate), data={"payout_method": "UPI"},
                follow_redirects=False)

    assert _details(affiliate) == {"payout_method": "UPI", "pan_provided": False}


# ---------------- refusals ----------------

@pytest.mark.parametrize("bad", ["paypal", "upi", "BANK", "", "   ",
                                 "UPI 1234567890", "ABCDE1234F"])
def test_a_method_outside_the_allow_list_is_refused_and_changes_nothing(bad):
    """The last two are the cases that matter: an account number and a PAN-shaped string, which
    is what a free-text field next to the word "payout" eventually receives."""
    affiliate = _affiliate()
    client, _uid = _session("admin")

    response = client.post(PATH.format(affiliate),
                           data={"payout_method": bad, "pan_provided": "on"})

    assert response.status_code == 422, bad
    assert _details(affiliate) == {"payout_method": None, "pan_provided": False}


def test_an_unknown_creator_is_a_404():
    client, _uid = _session("admin")
    response = client.post(PATH.format(2_000_000_000), data={"payout_method": "UPI"})
    assert response.status_code == 404


# ---------------- no PAN value anywhere ----------------

def test_the_form_offers_no_field_for_a_pan_number():
    """R21.8. The indicator is a yes/no, and the page must not invite a number.

    Asserted against the rendered HTML rather than the handler, because the risk is somebody
    adding an input in good faith -- the handler would simply ignore it, and the PAN would still
    have been typed into a browser and posted to this host.
    """
    _affiliate()
    client, _uid = _session("admin")
    page = client.get("/admin/payouts")

    assert page.status_code == 200
    assert "Creator payout details" in page.text

    # Inspected as *input elements*, not as prose. The first version banned the phrase
    # "pan number" anywhere on the page and failed on the page's own reassurance that no PAN
    # number is stored -- which would have pushed the next person to delete the sentence that
    # tells an admin the truth. What must not exist is a control to type one into.
    import re

    pan_inputs = [
        tag for tag in re.findall(r"<input\b[^>]*>", page.text, flags=re.IGNORECASE)
        if "pan" in tag.lower()
    ]
    assert pan_inputs, "the PAN indicator control is missing entirely"
    for tag in pan_inputs:
        assert "checkbox" in tag.lower(), tag
    assert "name=pan_provided" in page.text


def test_the_column_stores_only_a_boolean():
    """R21.7, R21.8 at the schema level: there is nowhere here to put a PAN even by accident."""
    kind = one("""SELECT data_type FROM information_schema.columns
                  WHERE table_name='affiliates' AND column_name='pan_provided'""")
    assert kind["data_type"] == "boolean"


def test_a_creator_with_no_payout_row_still_gets_a_form():
    """The gap task 13.2 names. The payouts table joins `payouts`, so it shows only creators who
    already have one -- and PAN has to be collected before the first payout, which is exactly the
    creator that table could not reach."""
    affiliate = _affiliate()
    assert one("SELECT 1 AS x FROM payouts WHERE affiliate_id=%s", (affiliate,)) is None

    client, _uid = _session("admin")
    page = client.get("/admin/payouts")

    assert PATH.format(affiliate) in page.text


def test_an_incomplete_creator_is_listed_ahead_of_the_bound():
    """The list is a to-do list, so incomplete details sort first and the newest of those first.

    Asserted as "the incomplete creator is on the page" rather than by comparing positions
    against a complete one. The query carries `LIMIT 200` and this database has accumulated
    hundreds of affiliates from other tests, so a completed creator legitimately falls past the
    bound -- the first version of this test compared indexes and failed on that, which is the
    test being wrong about the data rather than the page being wrong about the order.
    """
    incomplete = _affiliate()
    client, _uid = _session("admin")

    page = client.get("/admin/payouts").text

    assert PATH.format(incomplete) in page, "a creator needing details must be reachable"
