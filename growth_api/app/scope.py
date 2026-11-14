"""Scoped_Accessor: the only creator-scoped query path (R15.1, R15.2, R15.3, R15.6).

A creator reads their own referrals, commissions and payouts and nothing else. That is a hard
guarantee rather than a convention, and three mechanisms carry it:

1. **No instance without a resolved affiliate.** `for_token` is the only constructor;
   `__init__` refuses a direct call. So there is no way to hold a ScopedAccessor that is not
   already bound to exactly one affiliate (R15.3).
2. **Every query goes through `_q`, which refuses one that does not carry the bound
   identifier.** A method that forgot its `WHERE affiliate_id = %s` would pass review and
   return every creator's rows; `_q` raises instead of running it. The check is on the
   parameters *and* the SQL text, because either alone is defeatable.
3. **`portal.py` does not import `db`.** It holds no handle to issue an unscoped query with,
   which makes the boundary a fact about the import graph that a test asserts (R15.6).

**Row-level security is the documented upgrade path, and it is not in place** (R15.7).
Scoped_Accessor is this feature's enforcement mechanism. RLS is bypassed unconditionally by a
role holding `rolsuper` or `rolbypassrls`, and `growth-api` connects as `growth`, which both
owns the tables and is the cluster superuser -- so policies added today would be bypassed on
every query. Connecting as a non-superuser role is the prerequisite, and an owning role also
needs `FORCE ROW LEVEL SECURITY` per table. The two layers are defence in depth: this module
stops a query being written without its predicate; RLS would stop one that was.
"""
from dataclasses import dataclass

from . import tokens
from .db import q
from .mask import mask_email

#: Sentinel proving `__init__` was reached through `for_token`. Without it a caller could
#: build an accessor around any affiliate id it liked, which is the one thing R15.3 forbids.
_INTERNAL = object()


@dataclass(frozen=True, slots=True)
class Scope:
    """The one affiliate a request is bound to. Frozen: a scope that could be reassigned
    mid-request is a scope that can be widened mid-request."""

    affiliate_id: int
    code: str
    name: str
    status: str


class ScopedAccessor:
    """Every read a creator is allowed, and no way to express one they are not."""

    def __init__(self, scope: Scope, _key=None) -> None:
        if _key is not _INTERNAL:
            raise TypeError("build a ScopedAccessor through ScopedAccessor.for_token()")
        self._scope = scope

    @property
    def scope(self) -> Scope:
        return self._scope


    @classmethod
    def for_token(cls, token: str):
        """The accessor a live Creator_Token resolves to, or None (R15.2, R16.2).

        None for an unknown token, a revoked one, or anything that does not resolve to
        exactly one affiliate. The caller renders 404 either way -- not 403 -- so a probe
        cannot tell a wrong token from a revoked one.
        """
        aff = tokens.resolve(token)
        if aff is None:
            return None
        return cls(Scope(affiliate_id=aff["id"], code=aff["code"] or "",
                         name=aff["name"] or "", status=aff["status"]), _INTERNAL)

    def _q(self, sql: str, params: tuple):
        """The single exit to the database, and the gate R15.3 is enforced at.

        Two checks, because each catches what the other misses. The parameter check catches a
        query that constrains some *other* affiliate; the SQL-text check catches one that
        passes the id but never uses it. Neither is a comment a reviewer has to notice.
        """
        if self._scope.affiliate_id not in params:
            raise AssertionError("scoped query omits the bound affiliate id: " + sql[:60])
        if "affiliate_id" not in sql and "a.id" not in sql:
            raise AssertionError("scoped query does not constrain affiliate: " + sql[:60])
        rows = q(sql, params)
        # Masked here, at the single exit, rather than in each method that happens to
        # select an address (R17.4). A ScopedAccessor is creator-scoped by definition, so
        # nothing it returns should carry a full address, and putting it here means a method
        # added later cannot forget. The admin area reads the views directly and still sees
        # the real address (R17.6).
        for r in rows:
            if r.get("user_email"):
                r["user_email"] = mask_email(r["user_email"])
        return rows

    def summary(self) -> dict:
        """The headline totals (R14.2). Reads `affiliate_stats_minor`, not `affiliate_stats`:
        migration `010` keeps the latter at the eleven columns `002` defines, so the
        minor-unit totals this feature needs live only on the wider view."""
        rows = self._q("SELECT * FROM affiliate_stats_minor a WHERE a.id = %s",
                       (self._scope.affiliate_id,))
        return dict(rows[0]) if rows else {}

    def referred_accounts(self) -> list[dict]:
        """One row per referred account, email masked on the way out (R14.2, R17.4).

        The view does not mask; masking happens here, at the boundary, so the admin area can
        still read the full address from the same view (R17.6).
        """
        return self._q("SELECT user_email, min(signup_at) AS signup_at,"
                       " max(current_plan) AS current_plan,"
                       " sum(amount_minor) AS total_minor,"
                       " max(amount_currency) AS currency"
                       " FROM creator_commission_rows WHERE affiliate_id = %s"
                       " GROUP BY user_email ORDER BY 2 DESC NULLS LAST, 1",
                       (self._scope.affiliate_id,))

    def commissions(self) -> list[dict]:
        """One row per commission (R14.3, R14.4), newest first, with both currencies and the
        Fx_Rate_Record where one was applied."""
        return self._q("SELECT * FROM creator_commission_rows WHERE affiliate_id = %s"
                       " ORDER BY created_at DESC, commission_id DESC",
                       (self._scope.affiliate_id,))

    def payouts(self) -> list[dict]:
        """This creator's payouts, newest period first (R14.5)."""
        return self._q("SELECT * FROM payouts WHERE affiliate_id = %s"
                       " ORDER BY period DESC, id DESC", (self._scope.affiliate_id,))

    def payout_commissions(self, payout_id) -> list[dict]:
        """The commissions one payout settled (R14.5).

        Carries `affiliate_id = %s` as well as `payout_id = %s`, deliberately. `payout_id` is
        a guessable integer, and this is the one method that takes an identifier from the
        request -- so without the second predicate a creator could read another creator's
        payout by incrementing a number.
        """
        return self._q("SELECT * FROM creator_commission_rows WHERE payout_id = %s"
                       " AND affiliate_id = %s ORDER BY commission_id",
                       (payout_id, self._scope.affiliate_id))

    def clicks_by_content(self) -> list[dict]:
        """Clicks per content tag (R13.4). Analytics only -- no commission is derived here.

        `clicks` keys on `code`, not on an affiliate id, so this joins through `affiliates`
        rather than filtering on the code directly. That keeps `_q`'s assertion uniform: a
        code is a short public string and comparing one would make the gate weaker than the
        id comparison every other method gets.
        """
        return self._q("SELECT coalesce(c.utm_content, %s) AS tag, count(*) AS clicks"
                       " FROM clicks c JOIN affiliates a ON a.code = c.code"
                       " WHERE a.id = %s AND c.kind = 'affiliate'"
                       " GROUP BY 1 ORDER BY 2 DESC, 1",
                       ("untagged", self._scope.affiliate_id))

