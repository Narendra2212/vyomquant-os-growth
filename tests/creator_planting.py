"""Planting a generated `Creator` into the database, for the properties that render one.

Shared by the creator-portal properties rather than copied into each of them. The insert has to
satisfy `commissions_currency_mirror` and `commissions_base_mirror`, carry the minor-unit columns
so the portal has an amount to render rather than a dash, and leave the generated domain intact
because that domain is the fingerprint. Three copies of those constraints would drift apart.
"""
import secrets
from decimal import Decimal

from growth_api.app import tokens
from growth_api.app.db import one, q

from saas_strategies import _BASE_MULTIPLE, _RATE_PCT, Creator, Referral

#: Unique per run rather than per process: a counter alone would collide with the rows an
#: earlier run left behind, so a test would pass only against a fresh database.
RUN = secrets.token_hex(4)

#: A planted row has to be internally truthful as well as distinguishable, because the page shows
#: base, rate and earned side by side. The rate is the inverse of the base multiple, asserted
#: rather than assumed so a later edit to either one in the strategy cannot quietly start
#: planting rows whose arithmetic does not hold.
assert Decimal(_RATE_PCT) * _BASE_MULTIPLE == 100


def rupees(minor: int) -> str:
    """The NUMERIC value a minor-unit column mirrors.

    `commissions_currency_mirror` and `commissions_base_mirror` both require
    `*_inr = *_minor / 100` while the currency is INR, so the two representations have to be
    written together or the insert is refused.
    """
    return str(Decimal(minor) / 100)


def plant(creator) -> str:
    """Insert one generated creator with its referrals, and return its portal token.

    A per-call suffix is appended to the code and to the affiliate address, because `affiliates`
    holds unique constraints on both and Hypothesis draws the same label across examples. It is
    appended rather than prepended so the generated code stays a substring of the stored one,
    which is what keeps it usable as a fingerprint.

    The referred addresses take that suffix inside the local part and never in the domain. The
    domain is the fingerprint, because `mask_email` is what the page renders and it keeps the
    domain while destroying the local part. A suffix in the domain would make every fingerprint
    unique per example, and an isolation assertion would then hold vacuously.

    Status `payable` rather than `pending`, so each row reaches the summary card as well as the
    commissions table.
    """
    tag = RUN + secrets.token_hex(3)
    code = creator.code + "-" + tag
    aff = one("INSERT INTO affiliates (name,email,code,status,kind)"
              " VALUES (%s,%s,%s,'active','creator') RETURNING id",
              (creator.name, "p14-" + tag + "@x.test", code))["id"]
    for serial, r in enumerate(creator.referrals):
        local, _, domain = r.email.rpartition("@")
        # A suffix of its own, never the creator tag. The tag also goes into the affiliate
        # code, and the portal renders that code inside the referral link, so a shared
        # suffix would put the tail of every local part on the page legitimately and make
        # any "no more than the first character of the local part" assertion unsound.
        email = local + "-" + secrets.token_hex(4) + "@" + domain
        payment = "p14_" + tag + "_" + str(serial)
        q("INSERT INTO payments (payment_id,user_email,amount_inr,plan,amount_minor,currency)"
          " VALUES (%s,%s,%s,%s,%s,'INR')",
          (payment, email, rupees(r.base_minor), r.plan, r.base_minor))
        q("INSERT INTO attributions (user_email,kind,affiliate_id,code,status,source)"
          " VALUES (%s,'affiliate',%s,%s,'valid','click')", (email, aff, code))
        q("INSERT INTO commissions (affiliate_id,payment_id,user_email,base_inr,rate_pct,"
          "amount_inr,status,base_minor,amount_minor,amount_currency,src_base_minor,"
          "src_amount_minor,src_currency)"
          " VALUES (%s,%s,%s,%s,%s,%s,'payable',%s,%s,'INR',%s,%s,'INR')",
          (aff, payment, email, rupees(r.base_minor), _RATE_PCT, rupees(r.amount_minor),
           r.base_minor, r.amount_minor, r.base_minor, r.amount_minor))
    return tokens.issue(aff)


def fixed_creator(label: str, amount: int) -> Creator:
    """A `Creator` built directly rather than drawn.

    For the tests needing a creator that carries data but not a *generated* one. `.example()`
    outside a test body is discouraged by Hypothesis and needlessly random for a fixture that
    has only to exist. Built through the same `Creator` type, so `fingerprints()` returns the
    same list the generated properties use.
    """
    return Creator(index=0, name="Creator0" + label.capitalize(), code="c0-" + label,
                   domain="c0-" + label + ".example",
                   referrals=(Referral(email="a-r0@c0-" + label + ".example", plan="pro",
                                       base_minor=amount * _BASE_MULTIPLE,
                                       amount_minor=amount),))
