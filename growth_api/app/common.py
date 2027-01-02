"""Shared settings, auth and the draft/compliance helper used by every module."""
import json
import os
import secrets

from fastapi import Header, HTTPException

from . import compliance
from .db import one

API_KEY = os.getenv("GROWTH_API_KEY", "")
EVENT_SECRET = os.getenv("PRODUCT_WEBHOOK_SECRET", "")
DAILY_SEND_CAP = int(os.getenv("DAILY_SEND_CAP", "40"))
MIN_CREATOR_SCORE = int(os.getenv("MIN_CREATOR_SCORE", "60"))
AUTO_APPROVE_ACTIVATION = os.getenv("AUTO_APPROVE_ACTIVATION", "false").lower() == "true"
APP_URL = os.getenv("APP_URL", "https://vyomquant.in")



def require_key(x_api_key: str = Header(default="")):
    if not API_KEY or not secrets.compare_digest(x_api_key, API_KEY):
        raise HTTPException(401, "bad api key")


from .auth import require_role  # noqa: E402

require_owner = require_role("owner")
require_admin = require_role("admin")
require_manager = require_role("manager")
require_editor = require_role("editor")
require_viewer = require_role("viewer")


def save_draft(kind, channel, subject, body, contact_id=None, step=0, auto=False,
               org_id: int = 1, content_run_id: int | None = None):
    """Compliance-check a draft and store it.

    `org_id` and `content_run_id` were added with migration 044. `drafts` predates
    multi-tenancy and had no `org_id` at all, so a draft written for one organisation's story was
    landing in a globally visible table; the column defaults to 1 (the home organisation, where
    every existing row already was), which is why passing nothing keeps the old behaviour
    exactly. `content_run_id` ties the draft back to the Content Studio run that asked for it, so
    the Review inbox can show where a draft came from without scanning `content_run_outputs`.
    """
    res = compliance.check(body, channel, kind)
    final = res.fixed_text or body
    status = "rejected" if not res.ok else ("auto_approved" if auto else "pending")
    row = one("""INSERT INTO drafts (kind, contact_id, channel, subject, body, compliance, status,
                                     sequence_step, org_id, content_run_id)
                 VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id, status""",
              (kind, contact_id, channel, subject, final, json.dumps(res.as_dict()), status, step,
               int(org_id), content_run_id))
    return row


