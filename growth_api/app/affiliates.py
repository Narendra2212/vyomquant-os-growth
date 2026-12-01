"""Creator affiliate program.

Zero upfront. Creators earn 20-40% of the net revenue from every paid user who signs up through
their link, recurring for AFF_RECURRING_MONTHS. Tiered by how many active paid users they bring,
or a fixed rate written into their contract.
"""
import hashlib
import html
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import fx, llm, tokens
from .auth import ROLE_RANK, audit, current_user
from .common import APP_URL, require_admin, require_key, require_viewer, save_draft
from .db import one, q
from .mask import mask_email
# Names, not the module: this file already defines a function called `money()` (the legacy INR
# quantiser used by run_payouts), and `from . import money` would collide with it.
from .money import (Money, convert, display, from_major, parse_currency, percent_of,
                    to_major)
from .ui import admin_page

router = APIRouter()

PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")
TIERS = sorted((int(a), Decimal(b)) for a, b in
               (t.split(":") for t in os.getenv("AFF_TIERS", "0:20,10:30,25:40").split(",")))
RECURRING_MONTHS = int(os.getenv("AFF_RECURRING_MONTHS", "12"))
COOKIE_DAYS = int(os.getenv("AFF_COOKIE_DAYS", "60"))
HOLD_DAYS = int(os.getenv("AFF_HOLD_DAYS", "30"))
MIN_PAYOUT = Decimal(os.getenv("AFF_MIN_PAYOUT_INR", "1000"))
TDS_RATE = Decimal(os.getenv("TDS_RATE", "0.02"))            # confirm with your CA
TDS_THRESHOLD = Decimal(os.getenv("TDS_THRESHOLD_INR", "20000"))  # per affiliate per financial year
CONTRACT_VERSION = "v1"
DISPOSABLE = {"mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com", "yopmail.com",
              "trashmail.com", "getnada.com", "sharklasers.com", "temp-mail.org"}

CSS = """<meta name=viewport content="width=device-width,initial-scale=1"><style>
body{font:15px/1.55 system-ui;max-width:780px;margin:24px auto;padding:0 14px;background:#0b0f17;color:#e6e9ef}
a{color:#7fb4ff}.card{background:#151b26;border:1px solid #263042;border-radius:10px;padding:14px;margin:14px 0}
input,select,textarea{width:100%;box-sizing:border-box;background:#0b0f17;color:#e6e9ef;border:1px solid #263042;
border-radius:6px;padding:8px;margin:4px 0 10px;font:inherit}button{padding:9px 16px;border:0;border-radius:6px;
background:#2f7d5b;color:#fff;cursor:pointer;margin-right:6px}.muted{color:#8a94a6;font-size:13px}
table{width:100%;border-collapse:collapse}td,th{padding:6px;border-bottom:1px solid #263042;text-align:left}
.big{font-size:26px;font-weight:600}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
code{background:#0b0f17;padding:2px 6px;border-radius:4px}</style>"""


def _h(x):
    return hashlib.sha256((x or "").encode()).hexdigest()[:24]


def money(x) -> Decimal:
    return Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def tier_rate(active_paid: int) -> Decimal:
    rate = TIERS[0][1]
    for threshold, r in TIERS:
        if active_paid >= threshold:
            rate = r
    return rate


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:20] or "creator"
    return f"{s}-{secrets.token_hex(2)}"


# ---------------- tracking link ----------------

@router.get("/r/{code}")
def track(code: str, request: Request, c: str | None = None):
    code = code.lower()
    aff = one("SELECT id FROM affiliates WHERE code=%s AND status='active'", (code,))
    ref = None if aff else one("SELECT user_email FROM referral_codes WHERE code=%s", (code,))
    if not aff and not ref:
        return RedirectResponse(APP_URL, status_code=302)
    click_id = secrets.token_urlsafe(12)
    q("INSERT INTO clicks (id, kind, code, utm_content, ip_hash, ua_hash) VALUES (%s,%s,%s,%s,%s,%s)",
      (click_id, "affiliate" if aff else "referral", code, c,
       _h(request.client.host if request.client else ""), _h(request.headers.get("user-agent"))))
    medium = "creator" if aff else "referral"
    return RedirectResponse(f"{APP_URL}/?ref={code}&vq_click={click_id}&utm_source={medium}"
                            f"&utm_medium={medium}&utm_campaign={code}" + (f"&utm_content={c}" if c else ""),
                            status_code=302)


# ---------------- attribution + money (called from /events) ----------------

def attribute_signup(email: str, props: dict):
    """First touch that arrives with a valid code wins; never overwritten later.

    Analytics labelling only, from this feature onward (R13.3, R13.4, R13.7). The row it writes
    records which code and which piece of content a signup came through; it no longer decides
    whether anybody earns on that account, because `on_payment` now reads the SaaS_Platform
    relationship record for that (R13.1, R13.2) and a row written here carries `source = 'click'`.

    `AFF_COOKIE_DAYS` survives here and only here (R13.5): it is the window within which a
    `clicks` row may be *labelled* against this signup, which is what keeps `utm_content` -- the
    creator's per-video tag -- attached to the right visit. It gates no money.

    The `no matching click within window` flag reason is retired (R13.6). It had to go for a
    reason stronger than tidiness: it set `status = 'flagged'`, and a flagged row is one
    `on_payment` refuses to pay on, so a creator whose referral typed the code by hand would have
    had a commission blocked by the absence of a click -- the exact dependency R13.2 removes. The
    self-referral and disposable-domain checks stay, here and in `on_payment`.
    """
    code, click_id = (props.get("ref_code") or "").lower(), props.get("click_id")
    if not code or one("SELECT 1 FROM attributions WHERE user_email=%s", (email,)):
        return None
    click = one("SELECT * FROM clicks WHERE id=%s", (click_id,)) if click_id else None
    if click and (click["code"] != code or
                  (datetime.now(timezone.utc) - click["created_at"]).days > COOKIE_DAYS):
        click = None
    aff = one("SELECT id, email FROM affiliates WHERE code=%s AND status='active'", (code,))
    ref = None if aff else one("SELECT user_email FROM referral_codes WHERE code=%s", (code,))
    if not aff and not ref:
        return None
    owner = (aff or {}).get("email") or (ref or {}).get("user_email")
    status, reason = "valid", None
    if owner and owner.lower() == email:
        status, reason = "rejected", "self-referral"
    elif email.split("@")[-1] in DISPOSABLE:
        status, reason = "flagged", "disposable email domain"
    q("""INSERT INTO attributions (user_email, kind, affiliate_id, referrer_email, code, click_id, utm_content, status, flag_reason)
         VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
      (email, "affiliate" if aff else "referral", aff["id"] if aff else None,
       ref["user_email"] if ref else None, code, click_id, click["utm_content"] if click else None, status, reason))
    return status


def settlement_currency() -> str:
    """Settlement_Currency: the one currency commissions and payouts settle in (R6.7), default INR.

    Read per call rather than at import, which is `fx._env`'s reasoning: a deployment that edits
    `PAYOUT_SETTLEMENT_CURRENCY` is one restart away from using it rather than one rebuild, and a
    test can set it with `patch.dict(os.environ, ...)`.

    Upper-cased before the lookup because this is operator-entered text; `parse_currency`
    deliberately normalises nothing, so that it admits exactly the set Event_Ingest admits.

    An unrecognised code raises `money.BadCurrency` and is deliberately **not** deferred by the
    caller. A misconfigured settlement currency is not a provider gap: no hourly retry could ever
    resolve it, so a deferral would be a promise that cannot be kept, and the deployment should
    fail loudly instead.
    """
    return parse_currency(os.getenv("PAYOUT_SETTLEMENT_CURRENCY", "INR").strip().upper())


#: Indian Standard Time, as a fixed offset rather than through `zoneinfo`. IST has been UTC+05:30
#: with no daylight saving since 1955, so the offset is exact and carries no history to get wrong;
#: `zoneinfo` would add a `tzdata` dependency, which the standard library does not ship on Windows.
IST = timezone(timedelta(hours=5, minutes=30))


def _aware(when) -> datetime:
    """`when` as an aware timestamp, reading a naive one as UTC.

    Every timestamp this module is handed is aware in practice: psycopg returns `timestamptz` as
    aware datetimes and Event_Ingest parses an RFC 3339 offset. A naive one can only come from a
    caller that built it by hand, and UTC is the convention the rest of the application uses
    (`datetime.now(timezone.utc)` throughout), so it is read that way rather than guessed from
    whatever zone the host happens to be set to.
    """
    if not isinstance(when, datetime):
        raise TypeError("expected a datetime, not " + type(when).__name__)
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def _fx_day(paid_at: datetime) -> date:
    """The calendar day whose published rate converts this payment (R6.6).

    The day **in India**, not in UTC and not in the provider's zone. The obligation the rate
    values is Indian: the payout is made in INR from `COMPANY_JURISDICTION_CITY` (Orai, Uttar
    Pradesh), the threshold it feeds is Section 194H, and the books the amount lands in are kept
    on the Indian calendar -- so a payment has to convert at the rate for the day it happened
    *here*. It is a visible choice rather than a detail: a payment at 23:00 UTC falls on the next
    day in India, and the ECB published a different number that day.

    `fx.rate_for` refuses a `datetime` precisely so this decision cannot be defaulted. Which
    calendar day an instant falls on depends on the zone it is read in, and that belongs to the
    caller holding the payment timestamp.
    """
    return _aware(paid_at).astimezone(IST).date()


def _same_party(left, right) -> bool:
    """Whether two identifiers name the same party, ignoring case and surrounding whitespace.

    Both tolerances matter for R10.6. The identifiers arrive from a different repository through a
    webhook, so `" ACCT_9 "` and `"acct_9"` are one account and a byte comparison would pay a
    self-referral. `casefold` rather than `lower`, because it folds the non-ASCII cases `lower`
    misses. Either side empty is not a match: two unknowns are not the same party.
    """
    if not left or not right:
        return False
    return str(left).strip().casefold() == str(right).strip().casefold()


def _disposable(email: str) -> bool:
    """R13.6: the disposable-domain check, retained. `rsplit` so a multi-`@` address is read."""
    return (email or "").rsplit("@", 1)[-1].strip().casefold() in DISPOSABLE


def _mark_attribution(email: str, status: str, reason: str) -> None:
    """Record a refusal on the relationship itself, so the reason survives the request."""
    q("UPDATE attributions SET status=%s, flag_reason=%s WHERE user_email=%s",
      (status, reason, email))


def _defer(payment_id: str, email: str, reason: str, last_error: str | None = None) -> None:
    """Record that this payment could not produce a commission yet (R3.5, R6.6).

    `ON CONFLICT (payment_id) DO NOTHING`, so a redelivery writes no second row and resets no
    attempt count -- the deferral inherits the idempotency of the commission it stands in for
    (`006`). The first reason recorded wins for the same reason: a reason that changed under a
    retry would make the sweep's own history unreadable.
    """
    q("""INSERT INTO deferred_commissions (payment_id, user_email, reason, last_error)
         VALUES (%s,%s,%s,%s) ON CONFLICT (payment_id) DO NOTHING""",
      (payment_id, email, reason, last_error))


def _earning_affiliate(att: dict) -> dict | None:
    """The `affiliates` row that earns on this relationship, or None.

    **This is the classification seam.** `linking.classify` and `linking.rate_for` (task 9.1)
    become the authority; until they exist this reads the two sources they will read, in the same
    order and with the same meaning, so closing the seam changes no behaviour:

      * `attributions.affiliate_id`, which `attribute_signup` sets for a creator's own code; and
      * a **confirmed** `link_registry` row for the relationship's referrer account (R8.2, R9.1).
        A proposed or a rejected row classifies nobody (R9.2) -- that is the whole point of the
        registry, since a creator may hold a product account under another address and trusting an
        address match would let anyone who signs up with a creator's email collect their rate.
        `uq_link_account_confirmed` holds R9.6, so the join returns at most one row.

    R8.7 falls out of this instead of needing a branch: a person holding both an `affiliates` row
    and an ordinary SaaS account is found here for every referral attributed to that account, so
    the user-referral path in `on_payment` never sees them.

    What is deliberately **not** here: the User_Referrer rate and the lightweight
    `kind = 'user_referrer'` affiliates row that a User_Referrer commission needs (R8.6, R9.4,
    R12.1). `commissions.affiliate_id` is NOT NULL and references `affiliates(id)`, so no such
    commission can be written until something creates that row -- which is task 9.1 together with
    task 13, not this one. Until then an unmatched referrer has the payment recorded, no
    commission created, and the reason reported.
    """
    if att["affiliate_id"]:
        return one("SELECT * FROM affiliates WHERE id=%s", (att["affiliate_id"],))
    if att["referrer_account_id"]:
        return one("""SELECT a.* FROM affiliates a
                        JOIN link_registry l ON l.affiliate_id = a.id
                       WHERE l.account_id = %s AND l.state = 'confirmed'""",
                   (att["referrer_account_id"],))
    return None


def _contracted_rate(aff: dict) -> Decimal:
    """R8.4, R8.5: the contracted override when there is one, else the tier for the active count."""
    if aff["rate_override"] is not None:
        return Decimal(aff["rate_override"])
    active = one("SELECT active_paid_users n FROM affiliate_stats WHERE id=%s", (aff["id"],))["n"]
    return tier_rate(active)


def _to_settlement(src_base: Money, src_amount: Money, paid_at: datetime):
    """The pair of amounts in Settlement_Currency, plus the Fx_Rate_Record applied (R6.6, R10.7).

    Rate first, then convert. `src_amount` is already `rate_pct` of `src_base` in the payment's
    own currency, so the contracted percentage stays exact in the currency the contract is written
    against and the conversion is one documented rounding step on top of it. Converting first and
    then applying the rate would put two roundings between the payment and the commission and
    leave `rate_pct x base` untrue in both currencies.

    When the currencies match there is no record to store and none is invented: `fx.rate_for`
    raises `ValueError` for an identity pair rather than answering 1, because a row in `fx_rates`
    for INR/INR would attribute a number to a provider that published nothing. The caller stores
    NULL in the four FX columns and mirrors `src_*` onto the settlement amounts, so a reader never
    has to branch on "is this a converted row" to total a column.

    `RateUnavailable` propagates. The caller defers the commission; nothing is guessed.
    """
    target = settlement_currency()
    if src_base.currency == target:
        return src_base, src_amount, None
    record = fx.rate_for(src_base.currency, target, _fx_day(paid_at))
    return (convert(src_base, record.rate, target),
            convert(src_amount, record.rate, target), record)


def on_payment(email: str, payment_id: str, amount: Money, plan: str | None,
               paid_at: datetime, *, replay: bool = False):
    """Record a payment and create the commission it earns, if any (R10.1, R10.2).

    Growth_OS holds the only commission calculation in the combined system (R10.1); SaaS_Platform's
    own `referral_commissions`, `referral_wallets` and `referral_payouts` are read-only inputs
    (R10.2).

    **Eligibility comes from the SaaS_Platform relationship record, never from a click** (R13.1,
    R13.2). The `attributions` row has to carry `source = 'relationship'` to bear a commission; a
    click-sourced row is analytics (R13.4) and a payment behind one is deferred as
    `no_relationship` until `referral_linked` supplies the real record (R3.5, R13.7). No `clicks`
    row is read here at all, and `AFF_COOKIE_DAYS` is not consulted (R13.5).

    Returns `None` for a redelivered payment, and otherwise a dict carrying `commission`: the new
    commission's id, or None together with a `reason` naming why the payment earned nothing.

    The order of the gates below is load-bearing:

      1. the payment is recorded first and unconditionally, because every "no commission" outcome
         still has to leave the revenue on the books;
      2. the party refusals (R10.6, R13.6) come before the relationship gate, because they are
         terminal -- a self-referral is never payable, so deferring it would promise a retry that
         must always refuse;
      3. the FX lookup comes last, so a provider outage defers a commission that everything else
         has already agreed is owed.
    """
    # Not a legacy amount, and not a number. The legacy `props.amount_inr` shape is read as
    # `from_major(Decimal(value), "INR")` by Event_Ingest (task 5.3), which is the one place that
    # knows the old payload is INR; accepting a bare number here would make that assumption
    # invisible and unremovable.
    if not isinstance(amount, Money):
        raise TypeError("on_payment takes a Money amount, not " + type(amount).__name__)
    paid_at = _aware(paid_at)
    email = (email or "").strip().lower()

    # R6.2: the payment is a Money_Amount. `amount_inr` is kept truthful rather than dropped --
    # `005`'s `payments_currency_mirror` requires it to equal `amount_minor / 100` whenever the
    # currency is INR, and it is NOT NULL. For a payment in another currency the mirror is inert
    # and the column holds that currency's major units, which is the only figure this row has:
    # `payments` carries no settlement conversion, only the commission does.
    if replay:
        # The retry sweep (R3.5). The payment is already on the books and the only open
        # question is whether it can earn now, so the insert is skipped. That is what
        # separates a *replay* from a *redelivery*: a redelivery must change nothing
        # (R3.2), while a replay has to re-decide.
        if not one("SELECT 1 FROM payments WHERE payment_id=%s", (payment_id,)):
            return None
    else:
        inserted = one("""INSERT INTO payments (payment_id, user_email, amount_inr, plan,
                                                paid_at, amount_minor, currency)
                          VALUES (%s,%s,%s,%s,%s,%s,%s)
                          ON CONFLICT DO NOTHING RETURNING payment_id""",
                       (payment_id, email, to_major(amount), plan, paid_at,
                        amount.minor, amount.currency))
        if not inserted:
            return None  # R3.2, R3.3: a redelivery changes nothing, including the money

    perk = None  # the user-to-user referral reward, if this payment earns one; see below

    def refused(reason):
        out = {"commission": None, "payment_id": payment_id, "reason": reason}
        return out if perk is None else {**out, **perk}

    # At most one row per account: `attributions` is keyed on `user_email`.
    att = one("SELECT * FROM attributions WHERE user_email=%s", (email,))
    if att is None:
        _defer(payment_id, email, "no_relationship")
        return refused("no_relationship")

    aff = _earning_affiliate(att)

    # R10.6. Both identifier pairs are compared: the SaaS account identifiers the relationship
    # carries, and the email addresses -- the pre-feature check, retained by R13.6 and the only
    # pair a click-sourced row has. The relationship is recorded as `rejected`, which is the
    # record R10.6 asks for and is what stops the next payment re-deciding it.
    if (_same_party(att["referrer_account_id"], att["referred_account_id"])
            or _same_party(att["referrer_email"], email)
            or _same_party((aff or {}).get("email"), email)):
        if att["status"] != "rejected" or att["flag_reason"] != "self-referral":
            _mark_attribution(email, "rejected", "self-referral")
        return refused("self-referral")

    # R13.6, and it runs here as well as in `attribute_signup` so that a relationship recorded
    # straight from SaaS_Platform is held to the same check. It writes only when the row carries
    # no decision yet: `/admin/attributions` records an admin's review by setting `status` and
    # leaves `flag_reason` standing, so a reviewed address keeps the decision a human made.
    if _disposable(email) and att["status"] == "valid" and att["flag_reason"] is None:
        _mark_attribution(email, "flagged", "disposable email domain")
        att = dict(att, status="flagged", flag_reason="disposable email domain")

    if att["status"] != "valid":
        return refused(att["flag_reason"] or ("attribution " + att["status"]))

    # The user-to-user referral programme, unchanged. A free month for the referrer is a product
    # perk and not a commission, so R13.2 does not reach it and this does not read `source`. It is
    # computed rather than returned, because the commission question is still open afterwards: the
    # perk and a deferral are independent outcomes of one payment.
    #
    # `_earning_affiliate` is consulted first, which is R8.7: a referrer who also holds an
    # `affiliates` row earns their contracted rate on this payment instead of a free month.
    #
    # SEAM (tasks 9.1, 13): a User_Referrer's *commission* at `REF_USER_RATE_PCT`, marked
    # provisional (R8.6, R9.4), belongs with the lightweight `kind = 'user_referrer'` affiliates
    # row that `commissions.affiliate_id` requires. Until that exists this path pays the perk and
    # no commission, exactly as it did before this feature.
    if aff is None and att["kind"] == "referral":
        from .referrals import on_referee_payment
        perk = on_referee_payment(att["referrer_email"], email, payment_id)

    if att["source"] != "relationship":
        # R13.2 and R13.7: a code typed at signup, or a click, is not a relationship, whichever
        # programme it names. The payment is on the books and the commission waits for
        # `referral_linked` (R3.5) -- unconditionally, which is what the requirement says. It does
        # mean an organic payment from an account nobody referred leaves a deferral too; that is
        # the sweep's problem to age out (`COMMISSION_RETRY_LIMIT`, task 7.3) and not a reason for
        # this function to decide on its own that no relationship will ever arrive.
        _defer(payment_id, email, "no_relationship")
        return refused("no_relationship")

    if aff is None:
        return refused("unmatched_referrer")  # see `_earning_affiliate`: tasks 9.1 and 13
    if aff["status"] not in ("active", "paused"):
        return refused("affiliate " + aff["status"])  # recorded, no commission, and not an error

    # R10.5, as calendar months. The retired `days > RECURRING_MONTHS * 30.5` approximation was
    # wrong by up to five days over twelve months and wrong in a way that moved with the calendar:
    # it paid a thirteenth month across a February and cut the twelfth short across a long run of
    # 31-day months. `make_interval` adds months, so twelve months after 29 February 2024 is 28
    # February 2025 and the window closes on the anniversary in every year.
    #
    # The arithmetic is done on the Indian wall clock, for the reason `_fx_day` gives, and
    # `AT TIME ZONE` is what makes that explicit: `timestamptz + interval '12 months'` is
    # evaluated in the *session's* zone, so the same pair of timestamps could fall on either side
    # of a month boundary depending on which server asked. Converting both sides to one named zone
    # first removes the session from the answer.
    #
    # Strictly greater, because R10.5 says "more than": a payment exactly on the anniversary is
    # inside the window. `min(paid_at)` includes the payment just inserted, so a first payment is
    # always inside it.
    window = one("""SELECT min(paid_at) AS first_paid,
                           coalesce((%(paid_at)s::timestamptz AT TIME ZONE %(zone)s)
                                    > ((min(paid_at) AT TIME ZONE %(zone)s)
                                       + make_interval(months => %(months)s)), false)
                           AS beyond_window
                      FROM payments
                     WHERE user_email = %(email)s AND refunded_at IS NULL""",
                 {"paid_at": paid_at, "zone": "Asia/Kolkata",
                  "months": RECURRING_MONTHS, "email": email})
    if window["beyond_window"]:
        return refused("outside recurring window")

    rate = _contracted_rate(aff)
    src_base, src_amount = amount, percent_of(amount, rate)
    try:
        base, settled, record = _to_settlement(src_base, src_amount, paid_at)
    except fx.RateUnavailable as exc:
        # R6.6: never guess a rate. The payment stands, the commission waits for the hourly sweep,
        # and `str(exc)` is text `safe.safe_detail` built -- a closed vocabulary with no room for a
        # URL, a key or a provider response.
        _defer(payment_id, email, "fx_unavailable", str(exc))
        return refused("fx_unavailable")

    # R10.4. A relationship recorded after the account's first non-refunded payment is a claim on
    # revenue that predates it, so the commission is created and `flagged` for a human rather than
    # paid or dropped -- the money is owed under one reading of the relationship and not under
    # another, and `011` puts `flagged` inside `uq_commissions_live_payment` so this row and a
    # `pending` one cannot both exist. `run_payouts` only promotes `pending`, so a flagged
    # commission cannot reach a payout until an admin resolves it.
    #
    # `attributed_at` is the fallback only in theory: `011`'s `attributions_relationship_check`
    # requires a relationship-sourced row to carry `relationship_created_at`. It is kept for the
    # reason `fx._positive_rate` duplicates the table's CHECK -- a row written before that
    # constraint existed must not become an unflagged commission by default.
    created = att["relationship_created_at"] or att["attributed_at"]
    status = "flagged" if created and window["first_paid"] and created > window["first_paid"] \
        else "pending"

    row = one("""INSERT INTO commissions (affiliate_id, payment_id, user_email, rate_pct, status,
                                          base_inr, amount_inr,
                                          base_minor, amount_minor, amount_currency,
                                          src_base_minor, src_amount_minor, src_currency,
                                          fx_rate, fx_source, fx_observed_at, fx_rate_date)
                 VALUES (%s,%s,%s,%s,%s, %s,%s, %s,%s,%s, %s,%s,%s, %s,%s,%s,%s)
                 ON CONFLICT DO NOTHING RETURNING id""",
              (aff["id"], payment_id, email, rate, status,
               # The legacy mirrors, in Settlement_Currency: `005`'s `commissions_currency_mirror`
               # and `commissions_base_mirror` require both to equal their minor column over 100
               # while the settlement currency is INR, and both are NOT NULL.
               to_major(base), to_major(settled),
               base.minor, settled.minor, settled.currency,
               # R6.6: the source Money_Amount is stored even when no conversion happened, so
               # `src_*` always holds what the payment was actually made in and a reader needs no
               # branch. The four FX columns are the record applied, copied onto the row rather
               # than referenced, so the commission still explains itself after a rate is
               # corrected (R10.7).
               src_base.minor, src_amount.minor, src_base.currency,
               getattr(record, "rate", None), getattr(record, "source", None),
               getattr(record, "observed_at", None), getattr(record, "rate_date", None)))
    if row is None:
        # R10.3: a live commission for this payment already exists. Reachable only by a path that
        # inserted one between the payment insert above and here -- the retry sweep, a backfill --
        # and `uq_commissions_live_payment` is what makes that a no-op instead of a second claim.
        return refused("commission already exists")
    return {"commission": row["id"], "payment_id": payment_id, "affiliate_id": aff["id"],
            "status": status, "rate": float(rate), "amount": float(to_major(settled)),
            "amount_minor": settled.minor, "currency": settled.currency,
            "src_amount_minor": src_amount.minor, "src_currency": src_base.currency,
            "fx_rate": None if record is None else float(record.rate)}



#: The clawback insert, with the conflict target named rather than bare. The pre-feature code
#: used a bare ON CONFLICT DO NOTHING, which swallowed any unique violation -- so a clawback
#: arriving after a rate correction was silently dropped and the creator kept refunded money.
#: Naming (payment_id, adjustment_reason) absorbs only a redelivery of this same refund and
#: lets every other unique violation raise. The WHERE must be the literal the partial index
#: carries, or PostgreSQL cannot infer the arbiter.
_ADJUSTMENT_SQL = (
    "INSERT INTO commissions (affiliate_id, payment_id, user_email, rate_pct, status,"
    " adjustment_reason, base_inr, amount_inr, base_minor, amount_minor, amount_currency,"
    " src_base_minor, src_amount_minor, src_currency, fx_rate, fx_source, fx_observed_at,"
    " fx_rate_date) VALUES (%s,%s,%s,%s,'adjustment','refund_clawback',%s,%s,%s,%s,%s,"
    "%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (payment_id, adjustment_reason)"
    " WHERE status = 'adjustment' DO NOTHING RETURNING id"
)


def _negated(value):
    """-value, tolerating NULL so a column the migration left NULL stays NULL."""
    return None if value is None else -value


def _deferred_refund(payment_id: str, refunded_at: datetime) -> None:
    """Record a refund whose payment Growth_OS has not seen (R3.4, R11.6).

    deferred_refunds has no foreign key to payments on purpose: the row exists because the
    payment has not arrived, so a key would refuse the one row the table is for.
    """
    q("INSERT INTO deferred_refunds (payment_id, refunded_at) VALUES (%s,%s)"
      " ON CONFLICT (payment_id) DO NOTHING", (payment_id, refunded_at))


def on_refund(payment_id: str, refunded_at: datetime | None = None):
    """Withdraw the commission a refunded payment earned (R11.1, R11.2, R11.3, R11.6).

    refunded_at is the refund own timestamp, which Event_Ingest requires (R2.4). It is
    stored instead of now() because the refund count R5.3 reconciles is bounded by when the
    refund happened, not when Growth_OS heard of it; a late delivery would otherwise land in
    the wrong range and read as a divergence with no discoverable cause.

    Three outcomes. An unseen payment defers (R11.6). A live unsettled claim -- pending,
    payable or flagged with no payout -- becomes clawed_back (R11.1); flagged is in that set
    because 011 made it live inside uq_commissions_live_payment, and leaving it out would
    keep a claim standing on refunded revenue.
    A paid claim gets one adjustment row carrying the negated settlement amount (R11.2); the
    paid row is never rewritten, because it is the record of what was actually paid.
    """
    when = _aware(refunded_at) if refunded_at is not None else datetime.now(timezone.utc)
    if not one("SELECT 1 FROM payments WHERE payment_id=%s", (payment_id,)):
        _deferred_refund(payment_id, when)
        return {"payment_id": payment_id, "deferred": True, "reason": "unknown_payment"}
    q("UPDATE payments SET refunded_at=%s WHERE payment_id=%s AND refunded_at IS NULL",
      (when, payment_id))
    clawed = q("UPDATE commissions SET status='clawed_back' WHERE payment_id=%s"
               " AND status IN ('pending','payable','flagged') AND payout_id IS NULL"
               " RETURNING id", (payment_id,))
    paid = one("SELECT * FROM commissions WHERE payment_id=%s AND status='paid'",
               (payment_id,))
    adjusted = None
    if paid:
        adjusted = one(_ADJUSTMENT_SQL, (
            paid["affiliate_id"], payment_id, paid["user_email"], paid["rate_pct"],
            paid["base_inr"], _negated(paid["amount_inr"]),
            paid["base_minor"], _negated(paid["amount_minor"]), paid["amount_currency"],
            paid["src_base_minor"], _negated(paid["src_amount_minor"]),
            paid["src_currency"], paid["fx_rate"], paid["fx_source"],
            paid["fx_observed_at"], paid["fx_rate_date"]))
    voided = q("UPDATE referral_rewards SET status='void' WHERE payment_id=%s"
               " AND status IN ('pending','ready') RETURNING id", (payment_id,))
    return {"payment_id": payment_id, "refunded_at": when,
            "clawed_back": [r["id"] for r in clawed],
            "adjustment": None if adjusted is None else adjusted["id"],
            "rewards_voided": [r["id"] for r in voided]}


#: Retries before a deferred commission stops being swept and is listed for review
#: instead. Workflow 15 runs hourly, so the default of 24 is about a day before a human
#: is asked to look at it.
RETRY_LIMIT = int(os.getenv("COMMISSION_RETRY_LIMIT", "24").strip() or 24)


def _bump(payment_id: str, reason: str) -> None:
    """Record one failed attempt and why.

    The row is never deleted. `attempts` is what stops the sweep, and `last_error` is what
    tells an admin why -- a deferral that vanished would be the worst outcome available.
    """
    q("UPDATE deferred_commissions SET attempts = attempts + 1, last_error=%s"
      " WHERE payment_id=%s", ((reason or "")[:500], payment_id))


def _apply_deferred_refunds(limit: int) -> int:
    """R3.4: a refund that arrived before its payment is applied once the payment lands."""
    n = 0
    for d in q("SELECT * FROM deferred_refunds WHERE applied_at IS NULL"
               " ORDER BY created_at LIMIT %s", (limit,)):
        if not one("SELECT 1 FROM payments WHERE payment_id=%s", (d["payment_id"],)):
            continue
        on_refund(d["payment_id"], d["refunded_at"])
        q("UPDATE deferred_refunds SET applied_at=now() WHERE payment_id=%s",
          (d["payment_id"],))
        n += 1
    return n


def _retry_deferred_commissions(limit: int) -> tuple[int, int, int]:
    """R3.5: re-decide each deferred payment, now that a relationship or a rate may exist.

    A deferral past `RETRY_LIMIT` is skipped rather than retried for ever, and counted so
    the caller and the reconciliation page can say how many are waiting on a human.
    """
    earned = still = 0
    for d in q("SELECT * FROM deferred_commissions WHERE resolved_at IS NULL"
               " AND attempts < %s ORDER BY created_at LIMIT %s", (RETRY_LIMIT, limit)):
        p = one("SELECT * FROM payments WHERE payment_id=%s", (d["payment_id"],))
        if p is None:
            _bump(d["payment_id"], "no payments row for this deferral")
            still += 1
            continue
        out = on_payment(p["user_email"], p["payment_id"],
                         Money(p["amount_minor"], p["currency"]), p["plan"],
                         p["paid_at"], replay=True) or {}
        if out.get("commission"):
            q("UPDATE deferred_commissions SET resolved_at=now(), last_error=NULL"
              " WHERE payment_id=%s", (d["payment_id"],))
            earned += 1
        else:
            _bump(d["payment_id"], out.get("reason") or "still deferred")
            still += 1
    past = one("SELECT count(*) n FROM deferred_commissions WHERE resolved_at IS NULL"
               " AND attempts >= %s", (RETRY_LIMIT,))["n"]
    return earned, still, past


def retry_deferred(limit: int = 500) -> dict:
    """Apply what arrived late: deferred refunds first, then deferred commissions (R3.4, R3.5).

    Refunds first, deliberately. A refund and a commission for the same payment can both be
    waiting, and applying the refund first means the commission is created and immediately
    clawed back rather than created and left standing. The end state is the same either way;
    only this order never shows a creator money that had already been returned.
    """
    refunds = _apply_deferred_refunds(limit)
    earned, still, past = _retry_deferred_commissions(limit)
    return {"refunds_applied": refunds, "commissions_created": earned,
            "still_deferred": still, "past_retry_limit": past}


@router.post("/commissions/retry-deferred", dependencies=[Depends(require_key)])
def retry_deferred_route(limit: int = 500):
    """Workflow 15, hourly. `require_key` like every other n8n-called endpoint, and it
    renders no page, so Role_Rank does not apply to it (R18.5)."""
    return retry_deferred(limit)


# ---------------- application form (public) ----------------

@router.get("/join", response_class=HTMLResponse)
def join_form():
    tiers = " · ".join(f"{int(r)}% from {n} active paid users" for n, r in TIERS)
    return f"""<!doctype html>{CSS}<title>VyomQuant Creator Program</title>
<h1>VyomQuant Creator Program</h1>
<p>Make honest content about algorithmic trading. Earn <b>20–40% of the revenue</b> from every paid user
who joins through your link, <b>every month for {RECURRING_MONTHS} months</b>. Zero upfront, no minimum
audience. Built for small and growing creators.</p>
<p class=muted>{tiers}. Paid monthly via UPI/bank once you cross ₹{MIN_PAYOUT:,.0f}.</p>
<form method=post class=card>
<label>Name</label><input name=name required>
<label>Email</label><input name=email type=email required>
<label>Main platform</label><select name=platform>
<option>youtube</option><option>instagram</option><option>x</option><option>telegram</option>
<option>linkedin</option><option>tradingview</option><option>blog</option><option>discord</option><option>other</option></select>
<label>Channel / profile link</label><input name=channel_url required>
<label>Approx. followers</label><input name=audience_size type=number min=0>
<label>What do you teach? (one or two lines)</label><textarea name=about rows=3></textarea>
<label><input type=checkbox name=agree required style="width:auto"> I won't promise returns or profits, and I'll
disclose that I earn from my link.</label><br><br>
<button>Apply</button></form>"""


@router.post("/join", response_class=HTMLResponse)
def join_submit(name: str = Form(...), email: str = Form(...), platform: str = Form("other"),
                channel_url: str = Form(...), audience_size: int | None = Form(None), about: str = Form("")):
    email = email.strip().lower()
    q("""INSERT INTO affiliates (name, email, platform, channel_url, audience_size, notes)
         VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (email) DO NOTHING""",
      (name.strip(), email, platform, channel_url.strip(), audience_size, about[:1000]))
    return f"{CSS}<h2>Thanks, {html.escape(name)}!</h2><p>We review applications within 2 working days and will email you.</p>"


def invite_affiliate(aff_id: int, rate_override=None):
    """Approve: create code + private token, queue welcome email with contract link."""
    aff = one("SELECT * FROM affiliates WHERE id=%s", (aff_id,))
    code = aff["code"] or slugify(aff["name"])
    q("""UPDATE affiliates SET code=%s, rate_override=%s, status='invited' WHERE id=%s""",
      (code, rate_override, aff_id))
    # `creator_tokens` is the authority (R16.1), so the first token is issued through
    # Token_Manager rather than written straight to the mirror. A token minted only into
    # `affiliates.token` has no `creator_tokens` row, so `tokens.resolve` would not find it
    # and the portal would 404 for every newly invited creator.
    token = tokens.issue(aff_id, actor_id=(current_user() or {}).get("id"))
    contact = one("SELECT id FROM contacts WHERE lower(email)=%s OR (channel_url IS NOT NULL AND channel_url=%s)",
                  (aff["email"], aff["channel_url"]))
    if contact:
        q("UPDATE contacts SET stage='interested', email=coalesce(email,%s), updated_at=now() WHERE id=%s",
          (aff["email"], contact["id"]))
    else:
        contact = one("""INSERT INTO contacts (kind, name, email, channel_url, platform, audience_size, stage, source)
                         VALUES ('creator',%s,%s,%s,%s,%s,'interested','affiliate') RETURNING id""",
                      (aff["name"], aff["email"], aff["channel_url"], aff["platform"], aff["audience_size"]))
    # stop any cold sequence still queued for this person
    q("UPDATE drafts SET status='rejected', reviewer_note='joined program' WHERE contact_id=%s AND kind IN ('outreach','followup') AND status IN ('pending','approved')",
      (contact["id"],))
    q("UPDATE affiliates SET contact_id=%s WHERE id=%s", (contact["id"], aff_id))
    rate_txt = f"a fixed {rate_override}%" if rate_override else \
        " / ".join(f"{int(r)}%" for _, r in TIERS) + " (rises as you bring more paid users)"
    body = (f"Hi {aff['name'].split()[0]},\n\nWelcome to the VyomQuant Creator Program. Your revenue share is {rate_txt}, "
            f"recurring for {RECURRING_MONTHS} months on every paid user from your link.\n\n"
            f"1) Review and accept the agreement: {PUBLIC_URL}/contract/{token}\n"
            f"2) Your dashboard (link, stats, earnings): {PUBLIC_URL}/p/{token}\n"
            f"3) Your link activates once you accept: {PUBLIC_URL}/r/{code}\n\n"
            "Reply to this email with any questions.\n\nNarendra\nFounder, VyomQuant")
    save_draft("affiliate", "email", "Welcome to the VyomQuant Creator Program", body, contact_id=contact["id"])
    return {"code": code, "token": token}


# ---------------- contract (clickwrap) ----------------

def _md(md: str) -> str:
    out, in_list = [], False
    for line in md.splitlines():
        line = html.escape(line)
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        if line.startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{line[2:]}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if line.startswith("## "):
            out.append(f"<h3>{line[3:]}</h3>")
        elif line.startswith("# "):
            out.append(f"<h2>{line[2:]}</h2>")
        elif line.strip():
            out.append(f"<p>{line}</p>")
    return "\n".join(out + (["</ul>"] if in_list else []))


def render_contract(aff) -> str:
    tpl = (Path(__file__).parent / "templates" / f"creator_agreement_{CONTRACT_VERSION}.md").read_text()
    rate = (f"a fixed **{aff['rate_override']}%**" if aff["rate_override"] is not None else
            "tiered: " + ", ".join(f"**{int(r)}%** when the Creator has {n}+ active paid referred users" for n, r in TIERS))
    vals = {"creator_name": aff["name"], "creator_email": aff["email"], "channel_url": aff["channel_url"] or "",
            "code": aff["code"], "rate": rate, "months": RECURRING_MONTHS, "cookie_days": COOKIE_DAYS,
            "hold_days": HOLD_DAYS, "min_payout": f"{MIN_PAYOUT:,.0f}", "date": date.today().isoformat(),
            "company": os.getenv("COMPANY_LEGAL_NAME", "VyomQuant Technologies"),
            "jurisdiction": os.getenv("COMPANY_JURISDICTION_CITY", "[City]"), "version": CONTRACT_VERSION}
    for k, v in vals.items():
        tpl = tpl.replace("{{" + k + "}}", str(v))
    return tpl


@router.get("/contract/{token}", response_class=HTMLResponse)
def contract_page(token: str):
    aff = one("SELECT * FROM affiliates WHERE token=%s", (token,))
    if not aff:
        raise HTTPException(404)
    body = _md(render_contract(aff))
    if aff["contract_accepted_at"]:
        footer = f"<p class=card>Accepted by <b>{html.escape(aff['contract_accepted_name'])}</b> on {aff['contract_accepted_at']:%d %b %Y %H:%M UTC}.</p>"
    else:
        footer = """<form method=post class=card><label>Type your full legal name to accept</label>
        <input name=full_name required><label><input type=checkbox name=ok required style="width:auto">
        I have read and agree to this Agreement.</label><br><br><button>Accept agreement</button></form>"""
    return f"<!doctype html>{CSS}<title>Creator Agreement</title>{body}{footer}"


@router.post("/contract/{token}", response_class=HTMLResponse)
def contract_accept(token: str, request: Request, full_name: str = Form(...)):
    aff = one("SELECT * FROM affiliates WHERE token=%s AND status='invited'", (token,))
    if not aff:
        raise HTTPException(400, "Invitation not found or already accepted.")
    q("""UPDATE affiliates SET status='active', contract_version=%s, contract_accepted_at=now(),
         contract_accepted_name=%s, contract_accepted_ip_hash=%s WHERE id=%s""",
      (CONTRACT_VERSION, full_name.strip(), _h(request.client.host if request.client else ""), aff["id"]))
    q("UPDATE contacts SET stage='onboarded' WHERE id=%s", (aff["contact_id"],))
    return RedirectResponse(f"/p/{token}", status_code=303)


# The creator dashboard moved to `portal.py` (task 12.2). It is not re-exported here:
# `portal.py` deliberately does not import `db`, and that import boundary is the mechanism
# for R15.6 -- a shim in this module would hand it a query handle again.


# ---------------- admin ----------------

@router.get("/admin/affiliates", response_class=HTMLResponse, dependencies=[Depends(require_viewer)])
def admin_affiliates():
    apps = q("SELECT * FROM affiliates WHERE status='applied' ORDER BY created_at")
    stats = q("SELECT * FROM affiliate_stats WHERE status IN ('invited','active','paused') ORDER BY paid_users DESC, clicks DESC")
    opts = "<option value=''>Tiered (20→30→40%)</option>" + "".join(f"<option>{r}</option>" for r in (20, 25, 30, 35, 40))
    a_html = "".join(f"""<div class=card><b>{html.escape(a['name'])}</b> · {a['platform']} · {a['audience_size'] or '?'} followers ·
      <a href="{html.escape(a['channel_url'] or '#')}" target=_blank>profile</a><div class=muted>{html.escape(a['notes'] or '')}</div>
      <form method=post action="/admin/affiliates/{a['id']}"><select name=rate>{opts}</select>
      <button name=action value=approve>Approve + send contract</button><button name=action value=decline class=bad>Decline</button></form></div>"""
                     for a in apps) or "<p class=muted>No new applications.</p>"
    s_html = "".join(f"<tr><td>{html.escape(s['name'])}</td><td>{s['code']}</td><td>{s['status']}</td><td>{s['clicks']}</td>"
                     f"<td>{s['signups']}</td><td>{s['paid_users']}</td><td>₹{s['pending_inr']}</td><td>₹{s['payable_inr']}</td></tr>" for s in stats)
    flagged = q("SELECT user_email, code, flag_reason FROM attributions WHERE status='flagged' ORDER BY attributed_at DESC LIMIT 50")
    # R17.6: the unmasked address is for admin and above. A viewer or editor keeps this page,
    # since the review queue is part of their work, but reads the masked form, because the
    # address of a referred user is not theirs to hold. The action form goes with it: POST
    # /admin/attributions is already require_admin, so below admin it is a control that cannot
    # fire, and rendering it would have put the real address back on the page inside a hidden
    # input -- masking the cell while leaking the value next to it.
    me = current_user() or {}
    unmasked = ROLE_RANK.get(me.get("role") or "", 0) >= ROLE_RANK["admin"]

    def _addr(value):
        return html.escape(value or "") if unmasked else html.escape(mask_email(value))

    def _act(email):
        if not unmasked:
            return ""
        return (f'<form method=post action="/admin/attributions">'
                f'<input type=hidden name=email value="{html.escape(email)}">'
                '<button name=action value=valid>Valid</button>'
                '<button name=action value=rejected class=bad>Reject</button></form>')

    f_html = "".join(f"<tr><td>{_addr(f['user_email'])}</td><td>{f['code']}</td>"
                     f"<td>{html.escape(f['flag_reason'] or '')}</td>"
                     f"<td>{_act(f['user_email'])}</td></tr>" for f in flagged)
    # R10.4's second clause: a commission created with status `flagged` is on an admin review
    # surface. Listed and not actionable here on purpose -- resolving one is a decision about what
    # a creator is owed on revenue that predates their relationship, and the action that records
    # that decision belongs with the Unmatched_Queue work (task 9.2), not with the engine.
    # The amount is rendered from the minor-unit column through `money.display`, so a commission
    # settled in another currency is labelled with the currency it settled in (R6.8).
    flagged_k = q("""SELECT k.id, k.user_email, k.rate_pct, k.created_at, k.amount_minor,
                            k.amount_currency, a.name
                       FROM commissions k JOIN affiliates a ON a.id = k.affiliate_id
                      WHERE k.status = 'flagged' ORDER BY k.created_at DESC LIMIT 50""")
    k_html = "".join(f"""<tr><td>{html.escape(k['name'])}</td><td>{_addr(k['user_email'])}</td>
      <td>{k['rate_pct']}%</td><td>{display(Money(int(k['amount_minor'] or 0), k['amount_currency']))}</td>
      <td>{k['created_at']:%d %b %Y}</td></tr>""" for k in flagged_k)
    return admin_page("Creators", f"""<h1>Creators</h1><h2>Applications</h2>{a_html}
<h2>Creators</h2><div class=card><table><tr><th>Name</th><th>Code</th><th>Status</th><th>Clicks</th><th>Signups</th>
<th>Paid</th><th>Pending</th><th>Payable</th></tr>{s_html}</table></div>
<h2>Flagged attributions</h2><div class=card><table>{f_html or '<tr><td class=muted>None</td></tr>'}</table></div>
<h2>Flagged commissions</h2><div class=card><p class=muted>The referral relationship was recorded
after the account's first payment, so these are held for review and are in no payout total.</p>
<table>{k_html or '<tr><td class=muted>None</td></tr>'}</table></div>
<p class=muted>Public application page: <a href="/join" target=_blank>/join</a></p>""", "creators")


@router.post("/admin/affiliates/{aff_id}", dependencies=[Depends(require_admin)])
def admin_decide(aff_id: int, action: str = Form(...), rate: str = Form("")):
    if action == "approve":
        r = Decimal(rate) if rate else None
        if r is not None and not (Decimal(20) <= r <= Decimal(40)):
            raise HTTPException(400, "rate must be 20-40")
        invite_affiliate(aff_id, r)
        audit("creator_approved", f"affiliate #{aff_id}", f"rate {r or 'tiered'}")
    else:
        set_status(aff_id, "declined")
        audit("creator_declined", f"affiliate #{aff_id}")
    return RedirectResponse("/admin/affiliates", status_code=303)


#: Affiliate statuses that keep accepting the current Creator_Token (R16.7). `terminated`
#: and `declined` sit outside it, and reaching either revokes every token the affiliate
#: holds (R16.6) -- which also 404s `/contract/{token}`, because that route resolves through
#: the mirror `revoke_all` clears.
TOKEN_BEARING_STATUSES = ("invited", "active", "paused")


def set_status(aff_id: int, status: str, *, reason: str = "") -> int:
    """Move an affiliate to `status`, revoking its tokens when that ends access (R16.6).

    One place, so no future status change can forget the revocation -- which is the whole
    risk here: a terminated creator whose token still resolved would keep reading payout
    data. Returns the number of tokens revoked.
    """
    q("UPDATE affiliates SET status=%s WHERE id=%s", (status, aff_id))
    if status in TOKEN_BEARING_STATUSES:
        return 0
    user = current_user() or {}
    return tokens.revoke_all(aff_id, actor_id=user.get("id"),
                             reason=reason or ("status " + status))


@router.post("/admin/affiliates/{aff_id}/token/rotate",
             dependencies=[Depends(require_admin)])
def admin_rotate_token(aff_id: int, reason: str = Form("")):
    """R16.3, R16.4: rotate, queue the new link, and record who asked and why."""
    user = current_user() or {}
    tokens.rotate(aff_id, actor_id=user.get("id"), reason=reason or "rotated by admin")
    audit("creator_token_rotated", "affiliate #" + str(aff_id), reason)
    return RedirectResponse("/admin/affiliates", status_code=303)


@router.post("/admin/affiliates/{aff_id}/token/revoke",
             dependencies=[Depends(require_admin)])
def admin_revoke_token(aff_id: int, reason: str = Form("")):
    """R16.3: revoke every token and clear the mirror, so portal and contract both 404."""
    user = current_user() or {}
    n = tokens.revoke_all(aff_id, actor_id=user.get("id"),
                          reason=reason or "revoked by admin")
    audit("creator_token_revoked", "affiliate #" + str(aff_id), str(n) + " token(s)")
    return RedirectResponse("/admin/affiliates", status_code=303)


@router.post("/admin/attributions", dependencies=[Depends(require_admin)])
def admin_attr(email: str = Form(...), action: str = Form(...)):
    q("UPDATE attributions SET status=%s WHERE user_email=%s", (action if action in ("valid", "rejected") else "flagged", email))
    audit("attribution_" + action, email)
    return RedirectResponse("/admin/affiliates", status_code=303)


# ---------------- payouts ----------------

def _fy_start(d: date) -> date:
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def _hold_reason(aff: dict) -> str | None:
    """Why this creator cannot be paid yet, or None (R12.4, R21.7).

    Section 194H deduction precedes a first payout, so a missing PAN indicator is not a reason to
    skip the creator silently -- it is a reason to produce the statement and hold the transfer.
    Both gaps are reported together: telling an admin about one, waiting for a run, then telling
    them about the other is two weeks instead of one conversation.
    """
    missing = []
    if not aff.get("pan_provided"):
        missing.append("PAN indicator not recorded")
    if not (aff.get("payout_method") or "").strip():
        missing.append("no payout method")
    return "; ".join(missing) or None


@router.post("/payouts/run", dependencies=[Depends(require_key)])
def run_payouts(period: str | None = None):
    """Create one payout per creator for `period`, in Settlement_Currency (task 13.1).

    **Aggregated over `amount_minor`, not `amount_inr`.** That is the multi-currency fix R6.7
    asks for and it was a real arithmetic error, not a tidy-up: `commissions.amount_inr` is only
    constrained to mirror the minor units *when the currency is INR*
    (`commissions_currency_mirror`), so for a USD commission it holds whatever was written and
    summing it mixed two currencies into one number. `amount_minor` is the Settlement_Currency
    amount by construction: the engine converts at the recorded rate and keeps what the payment
    was actually made in on the separate `src_*` columns. So a creator whose referrals paid in
    USD and in INR still has one currency on `amount_currency` and receives one payout -- the
    conversion already happened, upstream, at a rate `fx_rate` records.

    **Both money representations are written on every insert**, which closes the gap
    `017_payout_holds.sql` describes: the old code wrote only the NUMERIC columns, so every
    payout row carried NULL minor units, `payouts_currency_mirror` permitted it (a CHECK rejects
    only on FALSE and a comparison against NULL is NULL), and `affiliate_stats_minor` COALESCEd
    the NULL sum to zero -- a creator who had been paid read "Paid to you" as zero on their own
    portal.

    **Only commissions already in Settlement_Currency are summed, and only those are attached.**
    Both the aggregate and the attaching UPDATE carry `amount_currency = settlement`, which makes
    the addition sound by construction rather than by assumption. Converting the rest here is not
    an option: it would apply a rate nobody recorded to money that was already struck at a
    recorded one, so the payout and the commission would disagree about the same referral. The
    commission engine owns conversion; this function owns addition.

    A commission outside Settlement_Currency therefore stays `payable` with no payout, and the
    response names it under `unsettled` so a run does not pass over money in silence. That is a
    report, not a fix -- it only arises if `PAYOUT_SETTLEMENT_CURRENCY` changed after commissions
    had been struck, and deciding what rate to restate history at belongs to whoever owns the
    books.

    **A held payout still attaches its commissions as `paid`, exactly as before this task.** The
    hold is a fact about the transfer and it lives on the payout row; `commissions.status='paid'`
    has always meant "settled into a struck statement" rather than "money has moved", because the
    old code set it while the payout was still `to_pay`. Keeping that meaning is what keeps
    `on_refund` correct: its three outcomes are an unseen payment, a live claim with no payout,
    and a claim inside a statement, and the third is answered with a contra `adjustment` row that
    nets off the next run. Leaving a held payout's commissions `payable` would invent a fourth
    state -- `payable` with a `payout_id` -- that neither branch matches, so a refund against a
    held payout would withdraw nothing at all. The creator-facing total is unaffected either way:
    `affiliate_stats.paid_out_inr` sums payouts `WHERE status='paid'`, so a held payout reads as
    zero paid out whatever its commissions say.
    """
    period = period or date.today().strftime("%Y-%m")
    settlement = settlement_currency()
    q(f"""UPDATE commissions k SET status='payable' FROM payments p
          WHERE p.payment_id=k.payment_id AND k.status='pending' AND p.refunded_at IS NULL
            AND k.created_at < now() - interval '{HOLD_DAYS} days'""")
    created = []
    for a in q("""SELECT affiliate_id,
                         coalesce(sum(amount_minor)
                                  FILTER (WHERE amount_currency = %s), 0) total_minor
                  FROM commissions
                  WHERE status IN ('payable','adjustment') AND payout_id IS NULL
                  GROUP BY affiliate_id""", (settlement,)):
        if one("SELECT 1 FROM payouts WHERE affiliate_id=%s AND period=%s",
               (a["affiliate_id"], period)):
            continue  # one payout per creator per period; a re-run changes nothing
        aff = one("SELECT * FROM affiliates WHERE id=%s", (a["affiliate_id"],))
        if aff is None:  # pragma: no cover - commissions.affiliate_id is a foreign key
            continue

        gross = Money(int(a["total_minor"]), settlement)
        gross_major = to_major(gross)
        if gross_major < MIN_PAYOUT:
            # Below the minimum, or nothing in Settlement_Currency to add up. Carried to the next
            # period, which is why no row is written: a payout row is a statement, and a
            # statement of an amount too small to transfer is one an admin has to dismiss.
            continue

        # R12.4: hold the transfer and say why, instead of booking a payout an admin cannot send.
        reason = _hold_reason(aff)

        fy_minor = one("""SELECT coalesce(sum(gross_minor),0) s FROM payouts
                          WHERE affiliate_id=%s AND created_at >= %s AND currency=%s""",
                       (a["affiliate_id"], _fy_start(date.today()), settlement))["s"]
        fy_paid = to_major(Money(int(fy_minor or 0), settlement))
        # TDS_THRESHOLD_INR and AFF_MIN_PAYOUT_INR keep their names and are read as
        # Settlement_Currency amounts. The `_INR` suffix is misleading once a deployment settles
        # in anything else, and renaming them would be worse: every existing `.env` would fall
        # back to the code default, moving a live payout threshold and a live tax threshold
        # without anyone editing a number.
        tds_major = (money(gross_major * TDS_RATE)
                     if fy_paid + gross_major > TDS_THRESHOLD else Decimal("0.00"))
        tds = from_major(tds_major, settlement)
        net = Money(gross.minor - tds.minor, settlement)

        payout = one("""INSERT INTO payouts (affiliate_id, period, gross_inr, tds_inr, net_inr,
                                             gross_minor, tds_minor, net_minor, currency,
                                             status, hold_reason)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                     (a["affiliate_id"], period, gross_major, tds_major, to_major(net),
                      gross.minor, tds.minor, net.minor, settlement,
                      "held" if reason else "to_pay", reason))

        # Attached whether or not the payout is held, so the statement stops moving under the
        # admin while they collect a PAN. `amount_currency=%s` is the load-bearing addition: the
        # gross above counted only Settlement_Currency commissions, so attaching any other one
        # would mark it settled by a payout that never included it.
        q("""UPDATE commissions SET payout_id=%s,
                 status=CASE WHEN status='payable' THEN 'paid' ELSE status END
             WHERE affiliate_id=%s AND status IN ('payable','adjustment')
               AND payout_id IS NULL AND amount_currency=%s""",
          (payout["id"], a["affiliate_id"], settlement))

        save_draft("affiliate", "email",
                   f"Your VyomQuant earnings for {period}: {display(net)}",
                   f"Hi {(aff['name'] or 'there').split()[0]},\n\n"
                   f"Your creator earnings for {period}:\nGross {display(gross)}\n"
                   f"TDS {display(tds)}\nNet payable {display(net)}\n\n"
                   + ("We'll transfer this within 7 days."
                      if reason is None else
                      "This is on hold until we have your payout details: " + reason + ".")
                   + f" Full breakdown: {PUBLIC_URL}/p/{aff['token']}\n\nNarendra",
                   contact_id=aff["contact_id"])
        # `gross` and `tds` are kept as major-unit floats alongside the new minor-unit fields.
        # Removing them would be a gratuitous break: `test_growth.py` has asserted on them since
        # before this feature, and those assertions passing unchanged is the evidence that the
        # move to minor-unit aggregation did not alter the INR arithmetic. Workflow 10 reads only
        # `period` and `payouts.length`, so nothing downstream depended on the shape either way.
        created.append({"affiliate_id": a["affiliate_id"], "currency": settlement,
                        "gross": float(gross_major), "tds": float(tds_major),
                        "net": float(to_major(net)),
                        "gross_minor": gross.minor, "tds_minor": tds.minor,
                        "net_minor": net.minor, "status": "held" if reason else "to_pay",
                        "hold_reason": reason})
    # Read after the loop, so it reports what the run genuinely could not settle rather than what
    # it had not reached yet. Empty on every deployment that never changed its settlement
    # currency, which is the point: the list existing at all is the signal.
    unsettled = [{"affiliate_id": r["affiliate_id"], "currency": r["currency"],
                  "commissions": r["n"], "total_minor": int(r["total_minor"])}
                 for r in q("""SELECT affiliate_id, amount_currency currency, count(*) n,
                                      sum(amount_minor) total_minor
                               FROM commissions
                               WHERE status IN ('payable','adjustment') AND payout_id IS NULL
                                 AND amount_currency <> %s
                               GROUP BY affiliate_id, amount_currency
                               ORDER BY affiliate_id, amount_currency""", (settlement,))]
    return {"period": period, "currency": settlement, "payouts": created,
            "unsettled": unsettled}


@router.get("/admin/payouts", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def admin_payouts():
    rows = q("""SELECT o.*, a.name, a.email, a.payout_method, a.pan_provided FROM payouts o JOIN affiliates a ON a.id=o.affiliate_id
               ORDER BY o.status DESC, o.created_at DESC LIMIT 200""")
    tr = "".join(f"""<tr><td>{html.escape(r['name'])}<div class=muted>{r['payout_method'] or 'method?'} · PAN {'✓' if r['pan_provided'] else '✗'}</div></td>
      <td>{r['period']}</td><td>₹{r['gross_inr']}</td><td>₹{r['tds_inr']}</td><td><b>₹{r['net_inr']}</b></td><td>{r['status']}</td>
      <td>{'' if r['status'] == 'paid' else f'<form method=post action="/admin/payouts/{r["id"]}"><input name=reference placeholder="UTR / UPI ref" required><button>Mark paid</button></form>'}</td></tr>"""
                 for r in rows)
    # Task 13.2. The two fields were displayed above and nothing set them, so a creator could sit
    # at "method? · PAN ✗" with no way to fix it from the product. Listed separately from the
    # payouts table on purpose: that table joins `payouts`, so it shows only creators who already
    # have a payout row -- and PAN has to be collected *before* the first one, which is exactly
    # the creator this page could not reach. Ordered so the incomplete ones come first.
    # Incomplete first, then newest first. `created_at DESC` rather than `name`, because this is
    # a to-do list and the alphabet is not a priority: ordering by name puts whoever signed up
    # most recently in the middle of the list, and the LIMIT then hides them entirely once the
    # roster grows past it. The creator an admin most likely needs is the one who just joined.
    creators = q("""SELECT id, name, email, kind, payout_method, pan_provided FROM affiliates
                    WHERE status IN ('active','applied')
                    ORDER BY pan_provided, (payout_method IS NOT NULL), created_at DESC
                    LIMIT 200""")
    options = "".join(
        f'<option value="{m}">{m}</option>' for m in PAYOUT_METHODS)
    detail_rows = "".join(f"""<tr><td>{html.escape(c['name'] or '')}
      <div class=muted>{html.escape(c['email'] or '')} · {html.escape(c['kind'] or '')}</div></td>
      <td>{html.escape(c['payout_method'] or '—')}</td>
      <td>{'✓' if c['pan_provided'] else '✗'}</td>
      <td><form method=post action="/admin/affiliates/{c['id']}/payout-details">
        <select name=payout_method required>
          <option value="">method…</option>{options}</select>
        <label class=chk><input type=checkbox name=pan_provided value=on> PAN collected</label>
        <button>Save</button></form></td></tr>""" for c in creators)
    details = ("<div class=card><b>Creator payout details</b>"
               "<p class=muted>Section 194H deduction precedes a first payout, so the PAN "
               "indicator and the method are recorded here. The indicator is a yes/no: no PAN "
               "number is stored anywhere in Growth OS, and account details are collected out of "
               "band.</p><table>"
               "<tr><th>Creator</th><th>Method</th><th>PAN</th><th></th></tr>"
               + (detail_rows or "<tr><td colspan=4 class=muted>No creators yet.</td></tr>")
               + "</table></div>")

    return admin_page("Payouts", f"""<h1>Payouts</h1><div class=card><table>
<tr><th>Creator</th><th>Month</th><th>Gross</th><th>TDS</th><th>Net</th><th>Status</th><th></th></tr>{tr}</table></div>
{details}
<p class=muted>Deposit TDS and file TDS returns with your CA. Collect PAN before the first payout.</p>""", "payouts")


@router.post("/admin/payouts/{payout_id}", dependencies=[Depends(require_admin)])
def mark_paid(payout_id: int, reference: str = Form(...)):
    """Record the transfer against the payout.

    `hold_reason=NULL` is new with task 13.1. A payout can reach this handler while `held` --
    the admin collected the PAN, the row's gap closed, and they sent the money without waiting
    for the next run, which is the whole reason 13.1 writes the statement up front. A reason left
    standing on a paid payout reads as an unresolved problem on the one surface an admin uses to
    find unresolved problems.

    The commissions this payout covers are already `paid`: `run_payouts` settles them on attach,
    held or not, and `run_payouts`' docstring explains why that has to stay true.
    """
    q("UPDATE payouts SET status='paid', reference=%s, paid_at=now(), paid_by=%s,"
      " hold_reason=NULL WHERE id=%s",
      (reference.strip(), current_user()["id"], payout_id))
    audit("payout_marked_paid", f"payout #{payout_id}", reference.strip())
    return RedirectResponse("/admin/payouts", status_code=303)


#: The payout methods `002` documents for `affiliates.payout_method`: "'UPI' / 'bank' (collect
#: details out of band)". A closed list rather than free text, and that is a privacy decision
#: rather than tidiness. A free-text field sitting next to the word "payout" is exactly where
#: somebody pastes a bank account number, a UPI handle or a PAN -- and `002` is explicit that the
#: details are collected out of band, so this column has no business holding any of them. An
#: allow-list means the worst a mistyped value can do is be refused.
PAYOUT_METHODS: tuple[str, ...] = ("UPI", "bank")


@router.post("/admin/affiliates/{affiliate_id}/payout-details",
             dependencies=[Depends(require_admin)])
def set_payout_details(affiliate_id: int, payout_method: str = Form(...),
                       pan_provided: str = Form("")):
    """Record the PAN indicator and the payout method (task 13.2; R21.7, R21.8).

    **`pan_provided` is a boolean and nothing else, by design.** R21.8 says Growth_OS sources the
    indicator from its own admin area and sources no PAN value from SaaS_Platform; this handler
    holds the other half of that promise, which is that no PAN value is stored *here* either.
    Section 194H needs to know whether a PAN was collected, not what it is, so the column answers
    only that -- and there is deliberately no field on the form to type one into. A screen that
    offered one would collect PANs into a table that has no business holding them, whatever the
    intent of whoever built the form.

    The method is checked against `PAYOUT_METHODS` rather than stored as typed, for the reason
    that constant records.
    """
    method = payout_method.strip()
    if method not in PAYOUT_METHODS:
        raise HTTPException(422, "Payout method must be one of: " + ", ".join(PAYOUT_METHODS))
    # Unchecked checkboxes are not submitted at all, so an absent value is a deliberate "no".
    has_pan = pan_provided.strip().lower() in {"on", "1", "true", "yes"}

    row = one("UPDATE affiliates SET payout_method=%s, pan_provided=%s WHERE id=%s"
              " RETURNING name", (method, has_pan, affiliate_id))
    if row is None:
        raise HTTPException(404, "No such creator")
    # The acting user is recorded: a PAN indicator decides whether tax is deducted, so who set it
    # is part of the record a CA would ask about.
    audit("payout_details_set", f"affiliate #{affiliate_id}",
          f"method={method} pan_provided={has_pan}")
    return RedirectResponse("/admin/payouts", status_code=303)


# ---------------- creator nudges ----------------

@router.post("/affiliates/nudges", dependencies=[Depends(require_key)])
def creator_nudges():
    n = 0
    for a in q("""SELECT * FROM affiliates WHERE status='invited' AND token IS NOT NULL
                 AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.contact_id=affiliates.contact_id AND d.subject LIKE 'Reminder:%%')
                 AND created_at < now() - interval '3 days'"""):
        save_draft("affiliate", "email", "Reminder: your VyomQuant creator link is waiting",
                   f"Hi {a['name'].split()[0]}, your link activates as soon as you accept the agreement: "
                   f"{PUBLIC_URL}/contract/{a['token']}\n\nNarendra", contact_id=a["contact_id"])
        n += 1
    for a in q("""SELECT a.* FROM affiliates a WHERE a.status='active' AND a.contract_accepted_at < now() - interval '14 days'
                 AND NOT EXISTS (SELECT 1 FROM clicks c WHERE c.code=a.code)
                 AND NOT EXISTS (SELECT 1 FROM drafts d WHERE d.contact_id=a.contact_id AND d.subject LIKE 'Content ideas%%')"""):
        ideas = llm.creator_content_ideas({"name": a["name"], "platform": a["platform"], "about": a["notes"]})
        save_draft("affiliate", "email", "Content ideas for your VyomQuant link", ideas["body"], contact_id=a["contact_id"])
        n += 1
    return {"drafted": n}
