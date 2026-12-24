"""The content workspace: one navigation model for every content page.

Content creation used to be eleven sidebar entries -- studio, video pipeline, Veo, creative
studio, media library, two approval queues, social publishing, autopilot, two manual-posting
pages -- each a standalone island. They are now five stages of one workflow, in the order work
actually flows, and every page belongs to exactly one stage:

  Setup    connect platforms, AI and the video engine; accounts, destinations, groups
  Create   generate with AI (now or on a schedule), write by hand, video, footage, media
  Review   ONE inbox for everything waiting for a decision
  Publish  what goes out next, the calendar, and ONE manual-posting queue
  Results  what was published, and how it performed

The sidebar shows the stages (nav.FIRST_PARTY). Every page in a stage shows the same two bars
at the top -- the stages, and the stage's tabs -- which `ui.admin_page` injects from the request
path. That is why the detailed pages did not have to change to join the workspace, and why the
pages a module must not alter (studio.py, publishing.py) join it all the same.

Nothing here queries anything except the review/publish badges, and those never raise: a
database hiccup costs the badge, not the page.
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape as _esc


@dataclass(frozen=True, slots=True)
class Tab:
    label: str
    href: str
    #: Extra path prefixes that belong to this tab (detail pages under another URL).
    also: tuple[str, ...] = ()
    min_role: str = "viewer"


@dataclass(frozen=True, slots=True)
class Stage:
    key: str
    label: str
    blurb: str
    tabs: tuple[Tab, ...]

    @property
    def href(self) -> str:
        return self.tabs[0].href


OVERVIEW = Stage("pipeline", "Overview", "Everything at a glance",
                 (Tab("Overview", "/admin/pipeline"),))

STAGES: tuple[Stage, ...] = (
    Stage("setup", "1 · Setup", "Platforms, AI, video engine", (
        Tab("Platforms & keys", "/admin/pipeline/setup"),
        Tab("Accounts", "/admin/social/accounts"),
        Tab("Destinations & rules", "/admin/social/destinations"),
        Tab("Groups", "/admin/social/groups", min_role="editor"),
        Tab("Communities", "/admin/social/communities", min_role="editor"),
        Tab("API & webhooks", "/admin/developers", min_role="admin"),
        Tab("AI knowledge", "/admin/knowledge", min_role="viewer"),
        Tab("Postiz", "/admin/postiz", min_role="viewer"),
    )),
    Stage("create", "2 · Create", "Posts, carousels, videos", (
        Tab("Generate with AI", "/admin/pipeline/create"),
        Tab("Blog", "/admin/pipeline/blog"),
        Tab("Schedules", "/admin/autopilot"),
        Tab("Write a post", "/admin/social/compose"),
        Tab("Videos", "/admin/video"),
        Tab("Recordings", "/admin/creative"),
        Tab("Media library", "/admin/media"),
        Tab("Long-form", "/admin/studio", min_role="editor"),
    )),
    Stage("review", "3 · Review", "Approve what goes out", (
        Tab("Inbox", "/admin/pipeline/review", also=("/approvals",)),
        Tab("Bulk & history", "/admin/publishing"),
    )),
    Stage("publish", "4 · Publish", "Automatic and manual", (
        Tab("Going out", "/admin/pipeline/publish"),
        Tab("Calendar", "/admin/social/calendar"),
        Tab("Manual posting", "/admin/social/manual-queue",
            also=("/admin/social/export/", "/admin/manual")),
        Tab("Plugs", "/admin/social/plugs"),
    )),
    Stage("results", "5 · Results", "What went out", (
        Tab("Published", "/admin/pipeline/results"),
        Tab("Analytics", "/admin/social/analytics"),
        Tab("Comments", "/admin/social/inbox"),
    )),
)

ALL_STAGES = (OVERVIEW, *STAGES)

#: Old sidebar keys mapped to the stage that now owns the page, so a page that still passes its
#: old `active` key to admin_page lights up the right sidebar entry.
LEGACY_ACTIVE = {
    "studio": "create", "video": "create", "veo": "create", "creative": "create",
    "media": "create", "autopilot": "create",
    "approvals": "review", "publishing": "review",
    "manual": "publish",
    "social": "setup",
}


def _match(path: str, prefix: str) -> int:
    """Length of `prefix` if it owns `path`, else 0. A prefix owns itself and its sub-paths."""
    if path == prefix:
        return len(prefix) + 1          # exact beats any prefix of the same length
    if path.startswith(prefix.rstrip("/") + "/") or (prefix.endswith("/") and path.startswith(prefix)):
        return len(prefix)
    return 0


def locate(path: str) -> tuple[Stage, Tab] | None:
    """The stage and tab a request path belongs to, by longest matching prefix."""
    best: tuple[int, Stage, Tab] | None = None
    for stage in ALL_STAGES:
        for tab in stage.tabs:
            for prefix in (tab.href, *tab.also):
                n = _match(path, prefix)
                # /admin/pipeline is a prefix of every stage page; only claim it exactly.
                if stage is OVERVIEW and n and path != prefix:
                    continue
                if n and (best is None or n > best[0]):
                    best = (n, stage, tab)
    return (best[1], best[2]) if best else None


def counts() -> dict[str, int]:
    """Badges for the stage bar: items waiting for review, and manual posts waiting."""
    try:
        from .db import one
        row = one("""SELECT
            (SELECT count(*) FROM drafts WHERE status = 'pending') AS drafts,
            (SELECT count(DISTINCT item_id) FROM social_platform_targets
              WHERE status IN ('awaiting_review','changes_requested','draft')) AS posts,
            (SELECT count(*) FROM social_platform_targets
              WHERE status = 'failed') AS failed""") or {}
        return {"review": int(row.get("drafts") or 0) + int(row.get("posts") or 0),
                "publish": int(row.get("failed") or 0)}
    except Exception:  # noqa: BLE001
        return {}


def review_count() -> int | None:
    """The sidebar badge: everything waiting in the one Review inbox. None on a DB error."""
    c = counts()
    return c.get("review") if c else None


def bar(path: str, role_rank: int = 99) -> str:
    """The stage bar and the current stage's tabs, or "" for a page outside the workspace."""
    from .auth import ROLE_RANK

    found = locate(path)
    if not found:
        return ""
    current, tab_now = found
    badge = counts()
    stages = []
    for stage in ALL_STAGES:
        on = stage is current
        n = badge.get(stage.key)
        b = f' <span class=badge>{n}</span>' if n else ""
        stages.append(
            f'<a class="ws-stage{" on" if on else ""}" href="{_esc(stage.href)}"'
            f'{" aria-current=step" if on else ""}><b>{_esc(stage.label)}</b>{b}'
            f'<span>{_esc(stage.blurb)}</span></a>')
    tabs = ""
    visible = [t for t in current.tabs if role_rank >= ROLE_RANK.get(t.min_role, 0)]
    if len(visible) > 1:
        tabs = '<div class=ws-tabs role=tablist>' + "".join(
            f'<a role=tab class="ws-tab{" on" if t is tab_now else ""}"'
            f'{" aria-selected=true" if t is tab_now else ""} href="{_esc(t.href)}">'
            f'{_esc(t.label)}</a>' for t in visible) + "</div>"
    return (f'<nav class=ws aria-label="Content workflow"><div class=ws-stages>'
            f'{"".join(stages)}</div>{tabs}</nav>')


STYLE = """
.ws{margin:0 0 18px}
.ws-stages{display:flex;gap:6px;flex-wrap:wrap}
.ws-stage{flex:1;min-width:120px;padding:8px 10px;border:1px solid var(--line,#d0d7de);
  border-radius:8px;text-decoration:none;color:inherit;background:var(--card,#fff);line-height:1.25}
.ws-stage span:last-child{display:block;font-size:11px;opacity:.75}
.ws-stage.on{background:var(--accent,#2563eb);border-color:var(--accent,#2563eb);color:#fff;
  box-shadow:0 4px 14px color-mix(in srgb,var(--accent,#2563eb) 30%,transparent)}
.ws-stage{border-radius:12px;padding:10px 12px;transition:border-color .12s}
.ws-stage:hover{border-color:var(--accent,#2563eb);text-decoration:none}
.ws-stage .badge{font-size:11px}
.ws-tabs{display:inline-flex;gap:2px;flex-wrap:wrap;margin-top:12px;padding:4px;
  border-radius:12px;background:var(--chip,#eef2f8)}
.ws-tab{padding:6px 14px;text-decoration:none;color:var(--muted,#667085);border-radius:9px;
  font-size:14px;font-weight:550}
.ws-tab:hover{color:var(--text,#151a23);text-decoration:none}
.ws-tab.on{background:var(--panel,#fff);color:var(--text,#151a23);font-weight:650;
  box-shadow:0 1px 3px rgba(16,24,40,.12)}
"""
