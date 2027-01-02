"""Razorpay, read-only by construction: this module can only send GET.

A Razorpay API key is not limited to reading, so the key itself could do more than this code does.
Customer contact details are dropped before the result is recorded.
"""
from __future__ import annotations

import base64
import os
from datetime import datetime, timedelta, timezone

from ..schemas import i, obj
from ..tool_registry import Context, Tool, ToolFailure, register
from . import http
from .common import home_org

API = "https://api.razorpay.com/v1"
REQUIRES = ("RAZORPAY_READ_KEY_ID", "RAZORPAY_READ_KEY_SECRET")


def payments(days: int, *, cap: int = 1000) -> tuple[list[dict], bool]:
    """(payments, complete). `complete` is False when the cap stopped the read."""
    login = f"{os.environ['RAZORPAY_READ_KEY_ID'].strip()}:{os.environ['RAZORPAY_READ_KEY_SECRET'].strip()}"
    headers = {"Authorization": "Basic " + base64.b64encode(login.encode()).decode()}
    until = datetime.now(timezone.utc)
    start, end = int((until - timedelta(days=days)).timestamp()), int(until.timestamp())
    out: list[dict] = []
    while len(out) < cap:
        page = http.call_json(f"{API}/payments?from={start}&to={end}&count=100&skip={len(out)}",
                              service="Razorpay", headers=headers)
        items = page.get("items")
        if not isinstance(items, list):
            raise ToolFailure("bad_response", "Razorpay returned an unexpected shape.")
        out += [{"payment_id": p["id"], "amount_minor": p["amount"], "currency": p["currency"],
                 "status": p["status"], "amount_refunded_minor": p.get("amount_refunded") or 0,
                 "created_at": datetime.fromtimestamp(p["created_at"], timezone.utc).isoformat(),
                 "error_code": p.get("error_code")} for p in items]
        if len(items) < 100:
            return out, True
    return out[:cap], False


def _list(ctx: Context, args: dict) -> dict:
    home_org(ctx)
    rows, complete = payments(args.get("days", 7), cap=200)
    return {"payments": rows, "complete": complete}


register(Tool("razorpay.list_payments", "Payments as Razorpay holds them, without contact details.",
              obj((), days=i(low=1, high=90)), {"payments": "array", "complete": "boolean"}, _list,
              "finance", scopes=("razorpay:read",), external=True, requires=REQUIRES,
              data_class="financial", per_hour=30))
