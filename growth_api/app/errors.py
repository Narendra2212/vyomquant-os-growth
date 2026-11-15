"""Error_Bridge: Shared_Sentry_Project issues, readable and resolvable inside Growth_OS.

Requirements 20.4, 20.5, 20.6, 20.7, 20.9.

Every outbound call goes through `integrations.call_action`, so this module holds no URL, no
opener and no credential handling of its own. That is the point of the single outbound path: a
second place that built a Sentry URL would be a second place a token could be logged or a
redirect followed off-host.

**Origin is read from a tag, and says "unknown" when it cannot be read.** Sentry `culprit` is a
code location, which is the same string for a library both systems share, and `platform` is the
language, which is Python on both sides. Neither identifies the system. The `system` tag does,
and an issue reported before this feature carries no such tag -- so `UNKNOWN` is the honest
answer for a large part of the existing project rather than an edge case. A tag value outside
`SYSTEMS` also reports `UNKNOWN`: a new system belongs in that mapping, and rendering an
unvetted tag value as a system name would be a claim this module cannot support.

**No retry on a failed call.** An admin clicked a button and is watching, so the honest answer
to a failure is the failure. A queue they cannot see would make a resolve look done when it is
not, and Sentry is the system of record for whether an issue is resolved.

**No token can reach the page.** Failure text is built by `safe.safe_detail` from a closed
vocabulary, an exception type, an integer status and variable *names*, so there is no free-form
parameter through which a credential, an origin or a response body could be rendered (R20.7).
Declaring `SENTRY_AUTH_TOKEN` in `probe_secret_envs` already puts its value in
`registry.secret_env_names()`, which `safe._secret_values()` reads on every log record, so the
redaction needs no new code here.

The routes live in `products.py`. Validation rule 5 fixes the Sentry route at
`/admin/products/sentry`, so the Error_Bridge page has to *be* that page rather than sit beside
it, and `products.py` already owns the entry lookup and the role check that page needs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException

from .auth import audit
from .integrations import _env, _validated_payload, call_action
from .safe import Reason, safe_detail

#: The Sentry tag the originating system is read from, and the two values it may carry. The
#: mapping is also the display name, so a system added here is added once.
SYSTEM_TAG = "system"
SYSTEMS = {"saas": "SaaS platform", "growth-os": "Growth OS"}

#: What an issue with no readable `system` tag reports. Every issue the project collected before
#: this feature looks like this, so it is the common case and not a corner.
UNKNOWN = "unknown"

#: Issues requested per page. Sentry pages at 25 by default, so the limit is sent explicitly.
DEFAULT_LIMIT = 50

#: The ceiling on a requested limit. Sentry refuses a larger page anyway; bounding it here means
#: a caller passing a huge number gets a page rather than a 400 from the provider.
MAX_LIMIT = 100

#: Named once: the org slug is configuration, read per call like every other variable, and
#: deliberately *not* declared as a credential. `safe._secret_values()` redacts every declared
#: credential of six characters or more from every log record, and an org slug is a readable
#: word -- declaring it would redact the company name from log lines across the application.
ORG_SLUG_ENV = "SENTRY_ORG_SLUG"


@dataclass(frozen=True, slots=True)
class Issue:
    """One unresolved issue: the five fields R20.4 names, plus the id the resolve action needs.

    Frozen, like the other records in this feature. The page renders a list built once, and a
    row that could be mutated between rendering and resolving is a row whose resolve button
    might address a different issue than the one the admin read.
    """

    id: str
    title: str
    origin: str                  # a key of SYSTEMS, or UNKNOWN
    event_count: int
    first_seen: datetime | None  # None when Sentry sent nothing parseable
    last_seen: datetime | None


def _timestamp(value: Any) -> datetime | None:
    """Parse a Sentry ISO timestamp, or None.

    Sentry writes `2031-03-07T09:14:22.123456Z`, and `fromisoformat` only learned to read a
    trailing `Z` in Python 3.11, so it is translated rather than relied upon. An unreadable
    value becomes None and renders as a dash: a timestamp this module cannot parse is not worth
    inventing, and R20.4 is satisfied by showing what Sentry sent or showing nothing.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _count(value: Any) -> int:
    """The event count as a whole number. Sentry reports `count` as a *string*, which is why
    this coerces rather than casting: an int() on the raw value would raise on "42" in some
    versions and on 42 in others. Anything unreadable counts as zero rather than failing the
    row, since a missing count must not hide an issue from the page."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _origin(issue: dict) -> str:
    """The originating system from the `system` tag, or `UNKNOWN` (R20.4).

    Two tag shapes are accepted, because Sentry serialises tags differently between the issue
    list and the issue detail and between versions: a list of `{"key": ..., "value": ...}`
    objects, and a plain mapping. `topValues` is read as well, which is the shape the detail
    endpoint uses for a tag with several observed values.
    """
    tags = issue.get("tags")
    value: Any = None
    if isinstance(tags, dict):
        value = tags.get(SYSTEM_TAG)
    elif isinstance(tags, list):
        for tag in tags:
            if not isinstance(tag, dict) or tag.get("key") != SYSTEM_TAG:
                continue
            value = tag.get("value")
            if value is None:
                top = tag.get("topValues")
                if isinstance(top, list) and top and isinstance(top[0], dict):
                    value = top[0].get("value")
            break
    return value if isinstance(value, str) and value in SYSTEMS else UNKNOWN


def _issue(row: dict) -> Issue:
    """One `Issue` from one Sentry row. Missing fields render empty rather than dropping the
    row: an issue with no title is still an issue an admin needs to see and resolve."""
    return Issue(
        id=str(row.get("id") or ""),
        title=str(row.get("title") or row.get("culprit") or "(untitled)"),
        origin=_origin(row),
        event_count=_count(row.get("count")),
        first_seen=_timestamp(row.get("firstSeen")),
        last_seen=_timestamp(row.get("lastSeen")),
    )


def list_unresolved(limit: int = DEFAULT_LIMIT) -> list[Issue]:
    """Unresolved issues from Shared_Sentry_Project (R20.4, R20.6).

    No `is:unresolved` query is sent: that endpoint applies it by default, and sending it would
    duplicate a provider default this module would then have to keep true. `limit` *is* sent,
    because the default page is 25 and a caller asking for fifty should get fifty.

    An issue with no id is dropped. It cannot be resolved, so rendering a resolve control for it
    would be a button that always fails.
    """
    org = _env(ORG_SLUG_ENV)
    if not org:
        raise HTTPException(
            status_code=424,
            detail=safe_detail(Reason.NOT_CONFIGURED, check_vars=[ORG_SLUG_ENV]),
        )
    bounded = max(1, min(int(limit), MAX_LIMIT))
    _status, body = call_action(
        "sentry", "list_issues",
        path_params={"org_slug": org}, query={"limit": str(bounded)},
    )
    rows = body if isinstance(body, list) else []
    issues = [_issue(row) for row in rows if isinstance(row, dict)]
    return [issue for issue in issues if issue.id][:bounded]


def resolve(issue_id: str, *, actor_id: int | None = None) -> None:
    """Set one issue resolved in Sentry and record who did it (R20.5).

    The body goes through `_validated_payload` rather than straight to the wire, even though it
    is a literal built here. That keeps the allow-list a property of every write rather than of
    the admin HTTP route alone, and it is what pins `status` to a value Sentry accepts -- an
    unrecognised status is a no-op on their side, which would read as success here.

    The audit row is written after the call, so a failed resolve records nothing. An audit line
    for a resolve that did not happen is worse than no line: it is the thing a later reader
    would trust.
    """
    body = _validated_payload("sentry", "resolve_issue", {"status": "resolved"})
    call_action("sentry", "resolve_issue",
                path_params={"issue_id": str(issue_id)}, payload=body)
    audit("sentry_issue_resolved", str(issue_id), "status=resolved",
          user={"id": actor_id} if actor_id is not None else None)


def _when(moment: datetime | None) -> str:
    """A timestamp for the page, or a dash.

    Converted to UTC before formatting, not merely labelled UTC. Sentry sends an offset and it
    is always Z in practice, but formatting an aware value in whatever offset it arrived with
    and then writing "UTC" beside it would print 09:14 for an instant that is 03:44 UTC. A
    naive value gets no zone label at all, since placing it in one would be a guess.
    """
    if moment is None:
        return "-"
    if moment.tzinfo is None:
        return moment.strftime("%d %b %Y %H:%M")
    return moment.astimezone(timezone.utc).strftime("%d %b %Y %H:%M") + " UTC"


def render_panel(entry) -> str:
    """The Error_Bridge page body (R20.4, R20.5).

    Every failure renders as a notice rather than raising: an unreachable Sentry is information
    an admin can act on, and a 500 on the product page is not. A 424 passes its own detail
    through, because `list_unresolved` already built that text with `safe_detail` and naming the
    variable to set is more useful than a generic probe error.
    """
    from .ui import esc

    try:
        issues = list_unresolved()
    except HTTPException as exc:
        if exc.status_code == 424:
            note = str(exc.detail)
        else:
            reason = (Reason.AUTH_REJECTED if exc.status_code in (401, 403, 502)
                      else Reason.PROBE_ERROR)
            note = safe_detail(reason, http_status=exc.status_code,
                               check_vars=list(entry.probe_secret_envs) + [ORG_SLUG_ENV])
        return '<div class="warnbox">' + esc(note) + "</div>"

    if not issues:
        return ('<div class="card"><h2>Unresolved issues</h2>'
                '<p class="muted">Nothing unresolved in the shared project.</p></div>')

    rows = []
    for issue in issues:
        action = "/admin/products/" + entry.key + "/issues/" + esc(issue.id) + "/resolve"
        rows.append(
            "<tr><td>" + esc(issue.title) + "</td>"
            "<td>" + esc(SYSTEMS.get(issue.origin, UNKNOWN)) + "</td>"
            "<td>" + esc(issue.event_count) + "</td>"
            "<td>" + esc(_when(issue.first_seen)) + "</td>"
            "<td>" + esc(_when(issue.last_seen)) + "</td>"
            '<td><form method="post" action="' + action + '">'
            "<button>Resolve</button></form></td></tr>"
        )
    return ('<div class="card"><h2>Unresolved issues</h2><table>'
            "<tr><th>Issue</th><th>System</th><th>Events</th>"
            "<th>First seen</th><th>Last seen</th><th></th></tr>"
            + "".join(rows) + "</table></div>")
