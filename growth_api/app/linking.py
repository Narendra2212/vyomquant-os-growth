"""Referrer_Classifier, Link_Registry and Unmatched_Queue (R8.1-8.8, R9.1-9.6).

Classification is a lookup, not a heuristic: a confirmed `link_registry` row means
Creator_Referrer, its absence means User_Referrer. An email match is recorded as a
*proposed* link and classifies nobody (R9.2) -- a creator may hold a product account
under another address, and trusting the match would let anyone signing up with a
creator's email collect that creator's rate.

`affiliates` is imported lazily inside `rate_for`, because `affiliates` reaches this
module and a module-level import would close the cycle. R9.6 is held by two partial
unique indexes in `008`, so nothing here looks before it writes.
"""
import os
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import ingest, tokens
from .affiliates import _h
from .auth import client_ip, current_user
from .common import require_admin
from .db import one, q
from .money import Money, display
from .ui import admin_page, esc

router = APIRouter()

#: Settlement_Currency for the provisional totals on the queue page (R6.7). Read from the
#: environment for the reason `portal.py` gives: the amounts summed here come from
#: `commissions.amount_minor`, and `UNMATCHED_SQL` groups by referrer rather than by currency, so
#: there is no per-row currency to render. Configuration is the only honest label.
SETTLEMENT = os.getenv("PAYOUT_SETTLEMENT_CURRENCY", "INR").strip().upper() or "INR"

Classification = Literal["creator_referrer", "user_referrer"]
CREATOR: Classification = "creator_referrer"
USER: Classification = "user_referrer"


#: The R9.5 rate correction. Keyed into `uq_commissions_adjustment` by its reason, so it
#: sits beside a refund clawback for the same payment instead of colliding with it.
CORRECTION_SQL = (
    "INSERT INTO commissions (affiliate_id, payment_id, user_email, rate_pct, status,"
    " adjustment_reason, amount_inr, amount_minor, base_inr, base_minor,"
    " amount_currency) VALUES (%s,%s,%s,%s,'adjustment','rate_correction',"
    "%s,%s,%s,%s,%s)"
    " ON CONFLICT (payment_id, adjustment_reason) WHERE status = 'adjustment'"
    " DO NOTHING")


#: R9.7. One row per unconfirmed referrer, with the referral code, how many accounts it
#: referred, the provisional total at stake and any proposed link awaiting a decision.
UNMATCHED_SQL = (
    "SELECT t.referrer_account_id AS account_id, min(t.code) AS code,"
    " count(DISTINCT t.user_email) AS referred_accounts,"
    " coalesce(sum(k.amount_minor) FILTER (WHERE k.provisional), 0) AS provisional_minor,"
    " (SELECT l.affiliate_id FROM link_registry l WHERE l.account_id ="
    "  t.referrer_account_id AND l.state = 'proposed' ORDER BY l.id LIMIT 1)"
    "  AS proposed_affiliate_id")
UNMATCHED_SQL += (
    " FROM attributions t LEFT JOIN commissions k ON k.user_email = t.user_email"
    " WHERE t.source = 'relationship' AND t.referrer_account_id IS NOT NULL"
    " AND NOT EXISTS (SELECT 1 FROM link_registry l WHERE l.account_id ="
    "   t.referrer_account_id AND l.state = 'confirmed')"
    " GROUP BY t.referrer_account_id ORDER BY 3 DESC, 1")


def _text(value) -> str | None:
    """A non-blank identifier, or None. Account ids arrive from another repository."""
    return (value.strip() or None) if isinstance(value, str) else None


def _confirmed_affiliate(account_id) -> dict | None:
    """The affiliate holding a confirmed link to this account, or None (R8.2, R9.1).

    A proposed or rejected row returns nothing, which is the point of the registry.
    `uq_link_account_confirmed` makes the answer unique, so R8.7 needs no branch.
    """
    account_id = _text(account_id)
    if account_id is None:
        return None
    return one("SELECT a.* FROM affiliates a JOIN link_registry l"
               " ON l.affiliate_id = a.id WHERE l.account_id = %s"
               " AND l.state = 'confirmed'", (account_id,))


def classify(referrer_account_id) -> Classification:
    """R8.2, R8.3. A confirmed link means Creator_Referrer, anything else User_Referrer."""
    return CREATOR if _confirmed_affiliate(referrer_account_id) else USER


def user_rate() -> Decimal:
    """The flat User_Referrer share (R8.6). Read per call so a restart suffices."""
    return Decimal(os.getenv("REF_USER_RATE_PCT", "20").strip() or "20")


def rate_for(referrer_account_id) -> tuple[Decimal, Classification]:
    """The percentage this referrer earns, with the classification it came from.

    `rate_override` is what a creator signed, so it beats the tier table (R8.4, R8.5);
    a referrer with no confirmed link earns the flat user share (R8.6).
    """
    aff = _confirmed_affiliate(referrer_account_id)
    if aff is None:
        return user_rate(), USER
    if aff["rate_override"] is not None:
        return Decimal(aff["rate_override"]), CREATOR
    from .affiliates import tier_rate
    n = one("SELECT active_paid_users n FROM affiliate_stats WHERE id=%s", (aff["id"],))
    return tier_rate(n["n"]), CREATOR


def _record_classification(account_id, now_is, actor_id=None, note=None) -> None:
    """Append a classification transition (R8.8). `was` is NULL on the first one.

    A repeat of the same classification records nothing, so the table stays a history of
    changes rather than a log of every event that happened to mention the account.
    """
    account_id = _text(account_id)
    if account_id is None:
        return
    prev = one("SELECT now_is FROM classification_history WHERE account_id=%s"
               " ORDER BY changed_at DESC, id DESC LIMIT 1", (account_id,))
    was = prev["now_is"] if prev else None
    if was == now_is:
        return
    q("INSERT INTO classification_history (account_id, was, now_is, actor_id,"
      " actor_note) VALUES (%s,%s,%s,%s,%s)",
      (account_id, was, now_is, actor_id, note))


def record_relationship(payload: dict) -> dict | None:
    """Record who earns on an account, from a `referral_linked` event (R8.1, R9.3).

    **Promotes rather than inserts.** `attributions` is keyed on `user_email`, so a
    click-sourced row for this address already holds the key -- the common case, because
    the user clicked the link. An INSERT would conflict on exactly those accounts. The
    promotion sets `source = 'relationship'`, which is what makes the row
    commission-bearing (R13.1, R13.2) -- a click-sourced row earns nothing.
    """
    props = payload.get("props") or {}
    email = (payload.get("email") or "").strip().lower()
    referrer = _text(props.get("referrer_account_id"))
    referred = _text(props.get("referred_account_id"))
    created = ingest.time_of(props.get("relationship_created_at"))
    code = (_text(props.get("ref_code")) or "").lower()
    if not email or referrer is None or created is None:
        return None
    aff = _confirmed_affiliate(referrer)
    # R10.6, checked here too so a relationship straight from SaaS_Platform is held to
    # the same rule as one that arrived through a click.
    self_ref = referred is not None and referrer.casefold() == referred.casefold()
    existing = one("SELECT 1 FROM attributions WHERE user_email=%s", (email,))
    if existing:
        q("UPDATE attributions SET source='relationship', referrer_account_id=%s,"
          " referred_account_id=%s, relationship_created_at=%s,"
          " affiliate_id=coalesce(%s, affiliate_id),"
          " code=coalesce(nullif(%s,''), code),"
          " status=CASE WHEN %s THEN 'rejected' ELSE status END,"
          " flag_reason=CASE WHEN %s THEN 'self-referral' ELSE flag_reason END"
          " WHERE user_email=%s",
          (referrer, referred, created, aff["id"] if aff else None, code,
           self_ref, self_ref, email))
    else:
        q("INSERT INTO attributions (user_email, kind, affiliate_id, code, source,"
          " referrer_account_id, referred_account_id, relationship_created_at,"
          " status, flag_reason)"
          " VALUES (%s,%s,%s,%s,'relationship',%s,%s,%s,%s,%s)",
          (email, "affiliate" if aff else "referral",
           aff["id"] if aff else None, code, referrer, referred, created,
           "rejected" if self_ref else "valid",
           "self-referral" if self_ref else None))
    kind = classify(referrer)
    _record_classification(referrer, kind)
    return {"email": email, "referrer_account_id": referrer,
            "classification": kind, "self_referral": self_ref}


def propose_link(affiliate_id: int, account_id: str) -> None:
    """Record an email match as a *proposal* (R9.2). It classifies nobody."""
    account_id = _text(account_id)
    if account_id is None:
        return
    if one("SELECT 1 FROM link_registry WHERE affiliate_id=%s AND account_id=%s",
           (affiliate_id, account_id)):
        return
    q("INSERT INTO link_registry (affiliate_id, account_id, state, proposed_by)"
      " VALUES (%s,%s,'proposed','email_match')", (affiliate_id, account_id))


def confirm_link(affiliate_id, account_id, *, actor=None, token=None,
                 ip_hash=None) -> int:
    """Confirm a link and recompute what it changes (R9.1, R9.5, R9.6, R9.8).

    Returns the number of provisional commissions recomputed. `uq_link_*_confirmed`
    refuse a second confirmed link rather than this function checking for one.
    """
    account_id = _text(account_id)
    if account_id is None:
        return 0
    actor_id = actor if isinstance(actor, int) else (actor or {}).get("id")
    row = one("SELECT id FROM link_registry WHERE affiliate_id=%s AND account_id=%s",
              (affiliate_id, account_id))
    if row:
        q("UPDATE link_registry SET state='confirmed', confirmed_at=now(),"
          " confirmed_by=%s, confirm_token=%s, confirm_ip_hash=%s WHERE id=%s",
          (actor_id, token, ip_hash, row["id"]))
    else:
        q("INSERT INTO link_registry (affiliate_id, account_id, state, proposed_by,"
          " confirmed_at, confirmed_by, confirm_token, confirm_ip_hash)"
          " VALUES (%s,%s,'confirmed',%s,now(),%s,%s,%s)",
          (affiliate_id, account_id, "creator" if token else "admin",
           actor_id, token, ip_hash))
    q("UPDATE affiliates SET saas_account_id=%s WHERE id=%s",
      (account_id, affiliate_id))
    _record_classification(account_id, CREATOR, actor_id, "link confirmed")
    return _recompute_provisional(affiliate_id, account_id)


def _recompute_provisional(affiliate_id, account_id) -> int:
    """One `rate_correction` adjustment per provisional commission (R9.5).

    Never an in-place rewrite: a commission already paid out cannot change its
    historical amount without making a settled payout statement false.
    """
    rate, _ = rate_for(account_id)
    rows = q("SELECT * FROM commissions WHERE provisional AND user_email IN"
             " (SELECT user_email FROM attributions WHERE referrer_account_id=%s)",
             (account_id,))
    from .money import Money, percent_of, to_major
    n = 0
    for c in rows:
        base = Money(c["base_minor"], c["amount_currency"])
        diff = percent_of(base, rate).minor - c["amount_minor"]
        if diff:
            q(CORRECTION_SQL, (affiliate_id, c["payment_id"], c["user_email"], rate,
              to_major(Money(diff, c["amount_currency"])), diff,
              c["base_inr"], c["base_minor"], c["amount_currency"]))
        q("UPDATE commissions SET provisional=false, affiliate_id=%s, rate_pct=%s"
          " WHERE id=%s", (affiliate_id, rate, c["id"]))
        n += 1
    return n


def unmatched() -> list[dict]:
    """Referrers with no confirmed link, and what an admin needs to decide (R9.7)."""
    return q(UNMATCHED_SQL)


# ---------------- Unmatched_Queue surface (task 9.2; R9.1, R9.3, R9.7, R9.8, R9.9) ----------------

@router.get("/admin/unmatched", response_class=HTMLResponse,
            dependencies=[Depends(require_admin)])
def unmatched_page():
    """R9.7, R9.9. One row per unconfirmed referrer, and what the decision rests on.

    `confirm_token` is deliberately not rendered. It is a live Creator_Token -- the same value
    that opens `/p/{token}` -- and this page is the one place an admin would see it written
    down. The columns here are the five R9.7 names and nothing else.
    """
    rows = unmatched()
    body = []
    for r in rows:
        proposed = r.get("proposed_affiliate_id")
        proposal = ("affiliate #" + esc(proposed) if proposed is not None
                    else "<span class=muted>none</span>")
        # The proposal pre-fills the field and never submits on its own: R9.2 is explicit that an
        # email match classifies nobody, so a human still presses the button.
        body.append(
            "<tr><td><code>" + esc(r["account_id"]) + "</code></td>"
            "<td><code>" + esc(r["code"]) + "</code></td>"
            "<td>" + esc(r["referred_accounts"]) + "</td>"
            "<td>" + esc(display(Money(int(r["provisional_minor"] or 0), SETTLEMENT))) + "</td>"
            "<td>" + proposal + "</td>"
            "<td><form method=post action='/admin/unmatched/confirm'>"
            "<input type=hidden name=account_id value='" + esc(r["account_id"]) + "'>"
            "<input name=affiliate_id type=number min=1 required placeholder='affiliate id'"
            " value='" + (esc(proposed) if proposed is not None else "") + "'>"
            " <button>Confirm link</button></form></td></tr>")
    table = ("<table><tr><th>Referrer account</th><th>Code</th><th>Referred</th>"
             "<th>Provisional</th><th>Proposed link</th><th></th></tr>"
             + ("".join(body) or "<tr><td colspan=6 class=muted>"
                                 "Nothing waiting: every referrer with a relationship has a "
                                 "confirmed link.</td></tr>")
             + "</table>")
    note = ("<p class=muted>While a referrer sits here, commissions are created at the "
            "user-referrer rate and marked provisional. Confirming a link recomputes each one "
            "at the creator rate and writes one rate-correction adjustment per commission, so a "
            "statement that has already been settled is never rewritten.</p>")
    return admin_page("Unmatched referrers",
                      "<div class=card><b>Unmatched referrers</b>" + note + table + "</div>",
                      active="/admin/unmatched")


@router.post("/admin/unmatched/confirm", dependencies=[Depends(require_admin)])
def confirm_from_queue(account_id: str = Form(...), affiliate_id: int = Form(...)):
    """R9.1, R9.8. The admin half of confirmation; the actor is recorded, not inferred.

    The acting user comes from `current_user()` -- the contextvar `require_role` sets -- rather
    than from a second `Depends(require_admin)` parameter. Both forms work, and the first draft
    had both; mutation testing then showed that deleting the route's `dependencies=[...]` failed
    no test, because the parameter was still enforcing the role. Two enforcement points mean
    neither one is load bearing and removing either is invisible. With one, deleting it turns
    every role test on this route red.
    """
    recomputed = confirm_link(affiliate_id, account_id, actor=current_user())
    return RedirectResponse("/admin/unmatched?recomputed=" + str(recomputed), status_code=303)


@router.post("/p/{token}/confirm-link", dependencies=[])
def confirm_from_portal(token: str, request: Request):
    """R9.3, R9.8. The creator half: the Creator_Token is the whole authorisation.

    **The account is read from the creator's own proposal, never from the request.** A form field
    naming the account would let any token holder confirm a link to any SaaS account -- and
    confirmation moves money, because it recomputes every provisional commission for that
    referrer at the creator rate. So the only thing this route will confirm is a `proposed` row
    that already names this affiliate.

    No proposal is a 404 rather than a 400, matching `portal.py`: a creator with nothing to
    confirm and a token that does not resolve are indistinguishable from outside, so neither
    tells a prober which it was.

    The token used, the timestamp and a hash of the source address are all recorded by
    `confirm_link` (R9.8). The address is hashed with `affiliates._h`, the helper the contract
    acceptance route already uses for exactly this, and read through `auth.client_ip` so that the
    value behind Caddy is the creator's address rather than the proxy's.
    """
    affiliate = tokens.resolve(token)
    if affiliate is None:
        raise HTTPException(404)
    proposal = one("SELECT account_id FROM link_registry WHERE affiliate_id=%s"
                   " AND state='proposed' ORDER BY id LIMIT 1", (affiliate["id"],))
    if proposal is None:
        raise HTTPException(404)
    confirm_link(affiliate["id"], proposal["account_id"],
                 token=token, ip_hash=_h(client_ip(request)))
    return RedirectResponse("/p/" + token, status_code=303)

