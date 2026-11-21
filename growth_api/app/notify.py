"""The central notification system shared by every expansion module.

One store, one API, one inbox. Requirement 6 lists notifications for tasks, chat, content and
the marketplace; writing four of those would guarantee four different de-duplication rules and
four preference screens.

Two design points worth stating, because both are load-bearing.

**De-duplication is the caller's declaration, enforced by the database.** A caller that knows
its notification should arrive at most once passes a `dedupe_key` naming the fact rather than
the attempt -- `task:41:deadline:24h`, not `task:41:deadline:24h:try3`. The partial unique index
`uq_notifications_dedupe` then makes the second insert a no-op. That is what lets the deadline
sweep run every fifteen minutes without warning somebody ninety-six times a day.

**Email is transactional, and the address is never a parameter.** The compliance gate and the
`drafts` approval queue exist for outbound *marketing* to `contacts`: unsubscribe links, ASCI
disclaimers, a daily send cap, human approval. A task-assignment email is none of those things,
and routing it through `drafts` would mean a team member's task notification waited for somebody
to approve it.

So internal email bypasses that pipeline -- and the thing that keeps the marketing path's
guarantees intact is that `_send_email` resolves the recipient from `users.id` and cannot be
handed an address. There is no parameter to pass a `contacts` row through. Email is also off by
default for every category (`DEFAULTS` below), so an operator opts in per category rather than
discovering outbound mail after the fact.
"""
from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import jobs
from .auth import current_user
from .common import require_viewer
from .db import one, q
from .orgs import require_org
from .ui import admin_page, esc

log = logging.getLogger(__name__)
router = APIRouter(tags=["notifications"])
TZ = os.getenv("DISPLAY_TZ", "Asia/Kolkata")
PUBLIC_URL = os.getenv("GROWTH_PUBLIC_URL", "http://localhost:8080").rstrip("/")

#: The coarse buckets a preference is expressed against. `notifications.category` and
#: `notification_preferences.category` both CHECK against this list in `012`, so adding one
#: needs a migration -- deliberately, because a category nobody can set a preference for is a
#: category that ignores the user's wishes.
CATEGORIES: tuple[str, ...] = ("task", "chat", "content", "marketplace", "system")

CATEGORY_LABEL = {
    "task": "Tasks",
    "chat": "Group chat",
    "content": "Content and publishing",
    "marketplace": "Strategy marketplace",
    "system": "System and security",
}

#: Delivery defaults for a user with no preference row. In-app on, email off, for every
#: category: a notification that only appears in the application is reversible, and an email
#: that should not have been sent is not. An operator turns email on per category.
DEFAULTS: dict[str, dict[str, bool]] = {c: {"in_app": True, "email": False} for c in CATEGORIES}

#: How many rows the inbox page shows. The badge counts all unread; the page shows a window.
PAGE_SIZE = 50


# ---------------- writing ----------------

def notify(
    user_ids,
    *,
    category: str,
    kind: str,
    title: str,
    body: str = "",
    link: str | None = None,
    entity_type: str | None = None,
    entity_id: str | int | None = None,
    dedupe_key: str | None = None,
    org_id: int | None = None,
    exclude_user_id: int | None = None,
) -> list[dict]:
    """Deliver one notification to each of `user_ids`. Returns the rows actually created.

    `exclude_user_id` is how a module avoids telling someone what they just did: the caller
    passes the whole audience and the actor's id, rather than every caller filtering its own
    recipient list and one of them forgetting.

    `dedupe_key` is suffixed per recipient, so "at most once" means at most once *per person*.
    A single key shared across an audience would deliver to whoever was first in the list and
    silently drop everybody else.

    Deduplicated and preference-suppressed rows are simply absent from the return value; there
    is no error case for "the user did not want this".
    """
    if category not in CATEGORIES:
        raise ValueError(f"unknown notification category {category!r}")
    ids = {int(u) for u in (user_ids if hasattr(user_ids, "__iter__") else [user_ids])}
    if exclude_user_id is not None:
        ids.discard(int(exclude_user_id))
    if not ids:
        return []

    created = []
    for user_id in sorted(ids):
        prefs = preferences_for(user_id).get(category, DEFAULTS[category])
        if not prefs["in_app"] and not prefs["email"]:
            continue
        key = f"{dedupe_key}:u{user_id}" if dedupe_key else None
        row = one(
            """INSERT INTO notifications (org_id, user_id, category, kind, title, body, link,
                                          entity_type, entity_id, dedupe_key, email_state)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING
               RETURNING *""",
            (org_id or _org_of(user_id), user_id, category, kind, title[:300], body[:2000], link,
             entity_type, str(entity_id) if entity_id is not None else None, key,
             "queued" if prefs["email"] else "skipped"),
        )
        if row is None:  # the key already existed: this notification has been delivered
            continue
        created.append(row)
        if prefs["email"]:
            # Enqueued rather than sent inline: SMTP is a network call, and a slow mail server
            # must not make a task assignment slow. The notification id is the idempotency key,
            # so a retried enqueue cannot produce a second email.
            jobs.enqueue(
                "notification_email",
                {"notification_id": row["id"]},
                org_id=row["org_id"],
                idempotency_key=f"notification_email:{row['id']}",
            )
    return created


def _org_of(user_id: int) -> int:
    row = one("SELECT org_id FROM users WHERE id = %s", (user_id,))
    if row is None:
        raise ValueError(f"no such user: {user_id}")
    return row["org_id"]


# ---------------- preferences ----------------

def preferences_for(user_id: int) -> dict[str, dict[str, bool]]:
    """Effective preferences for one user: stored rows over `DEFAULTS`.

    A missing row means the default applies, which is why creating a user writes no preference
    rows and adding a category needs no backfill.
    """
    effective = {c: dict(v) for c, v in DEFAULTS.items()}
    for row in q("SELECT category, in_app, email FROM notification_preferences WHERE user_id = %s",
                 (user_id,)):
        if row["category"] in effective:
            effective[row["category"]] = {"in_app": row["in_app"], "email": row["email"]}
    return effective


def set_preference(user_id: int, category: str, *, in_app: bool, email: bool) -> None:
    if category not in CATEGORIES:
        raise ValueError(f"unknown notification category {category!r}")
    q("""INSERT INTO notification_preferences (user_id, category, in_app, email)
         VALUES (%s, %s, %s, %s)
         ON CONFLICT (user_id, category)
         DO UPDATE SET in_app = EXCLUDED.in_app, email = EXCLUDED.email, updated_at = now()""",
      (user_id, category, in_app, email))


# ---------------- reading ----------------

def unread_count(user_id: int) -> int:
    """Unread total for the sidebar badge. Never raises.

    The badge renders on every page, so a database hiccup must cost the badge and nothing else --
    the same rule `nav.pending_drafts` follows for the approvals count.
    """
    try:
        row = one("SELECT count(*) AS n FROM notifications WHERE user_id = %s AND read_at IS NULL",
                  (user_id,))
        return int(row["n"]) if row else 0
    except Exception:
        return 0


def inbox(user_id: int, org_id: int, *, only_unread: bool = False, category: str = "",
          limit: int = PAGE_SIZE, offset: int = 0) -> list[dict]:
    """One user's notifications, newest first.

    Both `user_id` and `org_id` are in the predicate. The user id alone would be sufficient --
    a notification row belongs to exactly one user -- but carrying the organisation makes the
    isolation visible in the query rather than inferred from a join two tables away, and it is
    the predicate a tenant-isolation test can assert on.
    """
    where = ["user_id = %s", "org_id = %s"]
    params: list = [user_id, org_id]
    if only_unread:
        where.append("read_at IS NULL")
    if category in CATEGORIES:
        where.append("category = %s")
        params.append(category)
    params += [max(1, min(int(limit), 200)), max(0, int(offset))]
    return q(f"""SELECT id, category, kind, title, body, link, read_at,
                        to_char(created_at AT TIME ZONE '{TZ}', 'DD Mon HH24:MI') AS at
                   FROM notifications WHERE {' AND '.join(where)}
                  ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s""", tuple(params))


def mark_read(user_id: int, notification_ids=None) -> int:
    """Mark some or all of a user's notifications read. Returns rows affected.

    The user id is in the WHERE clause, not merely checked beforehand, so a forged id in the
    list cannot mark somebody else's notification read.
    """
    if notification_ids is None:
        rows = q("""UPDATE notifications SET read_at = now()
                     WHERE user_id = %s AND read_at IS NULL RETURNING id""", (user_id,))
        return len(rows)
    ids = [int(i) for i in notification_ids]
    if not ids:
        return 0
    rows = q("""UPDATE notifications SET read_at = now()
                 WHERE user_id = %s AND read_at IS NULL AND id = ANY(%s) RETURNING id""",
             (user_id, ids))
    return len(rows)


# ---------------- email delivery ----------------

@jobs.handler("notification_email")
def _send_email(job: dict) -> dict:
    """Send one notification by email. The job handler, so SMTP latency is off the request path.

    The recipient is read from the notification's `user_id` and nothing else. There is
    deliberately no address parameter: that is what makes it impossible for this path to reach a
    `contacts` row and bypass the suppression list, the unsubscribe link and the compliance gate
    that outbound marketing goes through.

    A missing `SMTP_HOST` is not an error. Most installations will run without email configured,
    and a handler that failed in that case would fill the operations page with noise for a
    feature nobody turned on.
    """
    from . import mailer

    notification_id = int(job["payload"]["notification_id"])
    row = one("""SELECT n.id, n.title, n.body, n.link, n.email_state, u.email, u.name
                   FROM notifications n JOIN users u ON u.id = n.user_id
                  WHERE n.id = %s""", (notification_id,))
    if row is None:
        return {"skipped": "notification no longer exists"}
    if row["email_state"] == "sent":
        return {"skipped": "already sent"}
    if not os.getenv("SMTP_HOST") or not os.getenv("SMTP_FROM"):
        q("UPDATE notifications SET email_state = 'skipped' WHERE id = %s", (notification_id,))
        return {"skipped": "SMTP is not configured"}

    link = f"\n\n{PUBLIC_URL}{row['link']}" if row["link"] else ""
    text = (f"Hi {row['name']},\n\n{row['body'] or row['title']}{link}\n\n"
            f"-- VyomQuant Growth OS\nChange what you are emailed about at "
            f"{PUBLIC_URL}/admin/notifications/preferences")
    try:
        mailer.send_email(row["email"], row["title"], text, from_name="VyomQuant Growth OS")
    except Exception:
        q("UPDATE notifications SET email_state = 'failed' WHERE id = %s", (notification_id,))
        raise
    q("UPDATE notifications SET email_state = 'sent' WHERE id = %s", (notification_id,))
    return {"sent_to_user": row["id"]}


# ---------------- routes ----------------

@router.get("/admin/notifications", response_class=HTMLResponse)
def notifications_page(user=Depends(require_viewer), unread: int = 0, category: str = "",
                       page: int = 1):
    org_id = require_org()
    page = max(1, int(page))
    rows = inbox(user["id"], org_id, only_unread=bool(unread), category=category,
                 limit=PAGE_SIZE, offset=(page - 1) * PAGE_SIZE)
    total_unread = unread_count(user["id"])

    def item(r):
        title = esc(r["title"])
        head = f'<a href="{esc(r["link"])}">{title}</a>' if r["link"] else title
        dot = "" if r["read_at"] else ' <span class=badge>new</span>'
        return (f'<tr><td class=muted style="white-space:nowrap">{esc(r["at"])}</td>'
                f'<td><span class=pill>{esc(CATEGORY_LABEL.get(r["category"], r["category"]))}</span></td>'
                f'<td><b>{head}</b>{dot}<div class=muted>{esc(r["body"])}</div></td></tr>')

    listing = "".join(item(r) for r in rows) or \
        '<tr><td colspan=3 class=muted>Nothing here.</td></tr>'
    cat_opts = "".join(
        f'<option value="{c}" {"selected" if c == category else ""}>{esc(CATEGORY_LABEL[c])}</option>'
        for c in CATEGORIES)
    nav_links = []
    if page > 1:
        nav_links.append(f'<a href="?page={page - 1}&unread={unread}&category={esc(category)}">← Newer</a>')
    if len(rows) == PAGE_SIZE:
        nav_links.append(f'<a href="?page={page + 1}&unread={unread}&category={esc(category)}">Older →</a>')

    return admin_page("Notifications", f"""<div class=row style="justify-content:space-between">
<h1>Notifications <span class=muted>({total_unread} unread)</span></h1>
<form method=post action="/admin/notifications/read"><button class=ghost
  {'disabled' if not total_unread else ''}>Mark all read</button></form></div>
<form class="card row" method=get>
  <div><label>Category</label><select name=category style="width:auto">
    <option value="">all</option>{cat_opts}</select></div>
  <label class=chk><input type=checkbox name=unread value=1 {'checked' if unread else ''}>Unread only</label>
  <button class=ghost style="align-self:flex-end">Filter</button>
  <a class="btn ghost" href="/admin/notifications/preferences" style="align-self:flex-end">Preferences</a>
</form>
<div class=card><table>{listing}</table>
<div class="row muted" style="margin-top:10px">{' · '.join(nav_links)}</div></div>""",
                      "notifications")


@router.post("/admin/notifications/read")
async def notifications_read(request: Request, user=Depends(require_viewer)):
    """Mark all unread read, or the ids named in the form. Redirects back to the inbox."""
    form = await request.form()
    raw = form.getlist("id")
    mark_read(user["id"], [i for i in raw if str(i).isdigit()] or None)
    return RedirectResponse("/admin/notifications", status_code=303)


@router.get("/admin/notifications/preferences", response_class=HTMLResponse)
def preferences_page(user=Depends(require_viewer), msg: str = ""):
    prefs = preferences_for(user["id"])
    rows = "".join(f"""<tr><td>{esc(CATEGORY_LABEL[c])}</td>
<td><label class=chk><input type=checkbox name="in_app_{c}" {'checked' if prefs[c]['in_app'] else ''}>In app</label></td>
<td><label class=chk><input type=checkbox name="email_{c}" {'checked' if prefs[c]['email'] else ''}>Email</label></td></tr>"""
                   for c in CATEGORIES)
    flash = f"<div class=flash>{esc(msg)}</div>" if msg else ""
    smtp = "" if os.getenv("SMTP_HOST") else (
        '<div class=warnbox>No SMTP server is configured, so email notifications will be '
        'recorded as skipped rather than sent. Set SMTP_HOST, SMTP_USER, SMTP_PASSWORD and '
        'SMTP_FROM to enable them.</div>')
    return admin_page("Notification preferences", f"""<h1>Notification preferences</h1>{flash}{smtp}
<p class=muted>These apply to you only. Turning both off for a category stops those
notifications being recorded at all.</p>
<form method=post class=card><table><tr><th>Category</th><th>In app</th><th>Email</th></tr>{rows}</table>
<button style="margin-top:12px">Save preferences</button></form>
<p><a href="/admin/notifications">← Back to notifications</a></p>""", "notifications")


@router.post("/admin/notifications/preferences")
async def preferences_save(request: Request, user=Depends(require_viewer)):
    form = await request.form()
    for category in CATEGORIES:
        set_preference(user["id"], category,
                       in_app=bool(form.get(f"in_app_{category}")),
                       email=bool(form.get(f"email_{category}")))
    return RedirectResponse("/admin/notifications/preferences?msg=Preferences+saved.",
                            status_code=303)


# ---------------- mention parsing ----------------

def mentioned_user_ids(text: str, org_id: int) -> list[int]:
    """User ids named by an `@mention` in `text`, within one organisation.

    Matches `@local@domain.tld` and `@local` against `users.email`, so `@narendra` and
    `@narendra@vyomquant.in` both resolve. The organisation is in the predicate, so a mention
    cannot reach across tenants however it is spelled, and only active users resolve -- a
    mention of a deactivated account notifies nobody rather than failing.
    """
    import re

    handles = {m.lower() for m in re.findall(r"@([A-Za-z0-9._%+-]+(?:@[A-Za-z0-9.-]+\.[A-Za-z]{2,})?)", text or "")}
    if not handles:
        return []
    rows = q("""SELECT id FROM users
                 WHERE org_id = %s AND active
                   AND (lower(email) = ANY(%s) OR lower(split_part(email, '@', 1)) = ANY(%s))""",
             (org_id, list(handles), list(handles)))
    return [r["id"] for r in rows]
