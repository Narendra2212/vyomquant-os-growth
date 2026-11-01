"""User-to-user referral program (double-sided).

Referee: REF_REFEREE_DISCOUNT_PCT off their first paid month.
Referrer: one free month (REF_REFERRER_REWARD) once the referee's first payment survives
REF_QUALIFY_DAYS without a refund. Capped at REF_MAX_REWARDS_PER_YEAR per referrer.
The product applies rewards: it polls /referrals/rewards/ready and confirms with /applied.
"""
import os
import secrets

from fastapi import APIRouter, Depends

from .common import require_key
from .db import one, q

router = APIRouter(prefix="/referrals", dependencies=[Depends(require_key)])

PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")
DISCOUNT = int(os.getenv("REF_REFEREE_DISCOUNT_PCT", "20"))
REWARD = os.getenv("REF_REFERRER_REWARD", "referrer_free_month")
QUALIFY_DAYS = int(os.getenv("REF_QUALIFY_DAYS", "14"))
MAX_PER_YEAR = int(os.getenv("REF_MAX_REWARDS_PER_YEAR", "12"))


@router.get("/code")
def get_code(email: str):
    """Product calls this to show a user their personal invite link."""
    email = email.lower()
    row = one("SELECT code FROM referral_codes WHERE user_email=%s", (email,))
    if not row:
        row = one("""INSERT INTO referral_codes (user_email, code) VALUES (%s,%s)
                     ON CONFLICT (user_email) DO UPDATE SET user_email=EXCLUDED.user_email RETURNING code""",
                  (email, "u-" + secrets.token_hex(3)))
    stats = one("""SELECT count(*) FILTER (WHERE status IN ('pending','ready','applied')) AS converted,
                          count(*) FILTER (WHERE status='applied') AS rewards_earned
                   FROM referral_rewards WHERE referrer_email=%s""", (email,))
    signups = one("SELECT count(*) n FROM attributions WHERE referrer_email=%s AND status='valid'", (email,))["n"]
    return {"code": row["code"], "link": f"{PUBLIC_URL}/r/{row['code']}", "signups": signups, **stats,
            "offer": f"Your friend gets {DISCOUNT}% off their first month; you get a free month when they subscribe."}


@router.get("/discount")
def discount(email: str):
    """Product calls at checkout: is this user's first payment discounted?"""
    email = email.lower()
    att = one("SELECT 1 FROM attributions WHERE user_email=%s AND kind='referral' AND status='valid'", (email,))
    paid_before = one("SELECT 1 FROM payments WHERE user_email=%s", (email,))
    return {"eligible": bool(att and not paid_before), "percent": DISCOUNT if att and not paid_before else 0}


def on_referee_payment(referrer: str, referee: str, payment_id: str):
    if one("SELECT 1 FROM referral_rewards WHERE referee_email=%s", (referee,)):
        return None  # only the first payment counts
    used = one("""SELECT count(*) n FROM referral_rewards WHERE referrer_email=%s
                  AND status IN ('pending','ready','applied') AND created_at > now() - interval '365 days'""",
               (referrer,))["n"]
    status = "capped" if used >= MAX_PER_YEAR else "pending"
    q(f"""INSERT INTO referral_rewards (referrer_email, referee_email, payment_id, reward, status, eligible_at)
          VALUES (%s,%s,%s,%s,%s, now() + interval '{QUALIFY_DAYS} days')""",
      (referrer, referee, payment_id, REWARD, status))
    return {"referral_reward": status}


@router.get("/rewards/ready")
def ready():
    q("""UPDATE referral_rewards r SET status='ready' FROM payments p
         WHERE p.payment_id=r.payment_id AND r.status='pending' AND r.eligible_at <= now() AND p.refunded_at IS NULL""")
    return q("SELECT id, referrer_email, referee_email, reward FROM referral_rewards WHERE status='ready' ORDER BY id")


@router.post("/rewards/{reward_id}/applied")
def applied(reward_id: int):
    q("UPDATE referral_rewards SET status='applied', applied_at=now() WHERE id=%s AND status='ready'", (reward_id,))
    return {"ok": True}
