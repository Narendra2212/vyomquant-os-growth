# Design Document

## Overview

Two modules, two Python files, two migrations, and nothing else new in the runtime. `app/chat.py`
and `app/marketplace.py` compose the components that already exist: `db.q`/`db.tx` for storage,
`auth.require_role` and `auth.audit` for access and audit, `orgs.require_org` for the tenant
predicate, `jobs` for everything that happens off the request path, `notify` for every message to
a person, `storage` for every byte of binary, `compliance.check` for every text that becomes
publicly visible, and `ui.admin_page` for every page. No package is added
(R29.6), no Compose service is added (R29.5), no scheduler is added (R29.7).

The two modules are not symmetrical, and it is worth saying why before the detail.

**Chat is a latency problem wearing a permissions problem's clothes.** The permission hierarchy
(R3) is the part that must not be got wrong, and it is answered by one function over two rows.
The part that constrains the architecture is R10: a message must appear in somebody else's open
view inside 3 seconds at p95, on a single uvicorn worker, with a data layer that opens and closes
a connection per statement. That rules the transport in (incremental polling) and rules a held-open
per-viewer stream out, and R10.9 makes the ruling observable rather than a preference. Everything
else in chat follows from those two: the permission answer is a pure function so a control cannot
appear for an action the handler refuses, and the poll answer is two SQL statements so a hundred
open views cost nothing between polls.

**The marketplace is an approval gate with an empty hole where an API will be.** The gate is the
product, in the sense `publishing.py` already established: a review step that can be bypassed
produces the paperwork of approval without the fact of it. So the governance rule — nothing
unapproved is ever transmitted for public listing — is enforced three times over: in the
transition table's `from_statuses`, in the claiming `UPDATE`'s `WHERE status = ...` predicate, and
in a fingerprint comparison at transmission time that catches any writer which changed content
without revoking the approval. The outbound push itself has zero implementations and says so.

### What this design reuses rather than rebuilds

Two existing modules are the reference implementations, and the design composes their shapes
rather than inventing new ones:

| Pattern | Taken from | Used here for |
| --- | --- | --- |
| Declarative transition table; one `check_*` function answering every permission question; `available_*` deriving the controls from it; append-only history; optimistic concurrency via `WHERE status = <the status read>` | `tasks.py` (`TRANSITIONS`, `check_transition`, `available_transitions`, `transition`) | `marketplace.ACTIONS` / `check_action` / `available_actions` / `perform`, and `chat.GROUP_ACTIONS` / `check_group_action` / `available_group_actions` |
| Permitted-source-state set inside the claiming `UPDATE`; compliance as a hard precondition of approval; append-only decision rows with individual and bulk modes distinguished by a parent row plus `bulk_of` children; organisation policy flags defaulting to the safe value with a missing row falling back to the strictest policy; an empty connector registry whose absence produces an explanatory refusal rather than a simulated success | `publishing.py` (`PUBLISHABLE`, `can_approve`, `approve`, `policy`, `CONNECTORS`, `_dispatch_publish`) | `marketplace.perform`, `listing_decisions`, `chat.policy`, `marketplace.PUBLICATION_INTERFACE` / `_dispatch_publication` |
| Derived-not-stored display values (`rollup`, `is_overdue`) with the Python predicate and the SQL predicate declared next to each other | `tasks.OVERDUE_SQL` / `is_overdue`, `publishing.rollup` | `chat.BODY_SQL` / `visible_body`, `marketplace.publication_state`, the resubmission count, every unread count |
| Per-recipient de-duplication through a `dedupe_key` naming the fact rather than the attempt | `notify.notify` | every chat and marketplace notification |
| Derived storage keys, extension allow-list corroborated by file signature, streamed size cap | `storage.save_stream` | chat attachments and listing supporting documents |
| Single-statement claim, exponential backoff, idempotency keys, `raise` as "not ready, look again" | `jobs` | the retention sweep, the activity digest, publication and withdrawal |

### Two places where this design needs a one-line amendment to the requirements

Both are contradictions inside the contract rather than design preferences. Neither is resolved
unilaterally; each is implemented the way recorded below, and flagged here so the choice is
visible and reversible.

**1. `rejected → draft` has no `Decision_Kind`.** R20.11 requires reopening a rejected Listing to
`draft`. R22.1 requires exactly one Review_Decision per Listing_Status change. The Decision_Kind
glossary closes the set at eleven values, none of which means "reopened after rejection":
`approval_revoked` would claim an approval was withdrawn when none existed. The alternatives were
to drop the reopen transition (leaving R20.11 unimplemented) or to mislabel it (leaving the audit
trail wrong). This design implements a twelfth Decision_Kind, `reopened`, present in the
`listing_decisions` CHECK constraint and in `DECISION_KINDS`, and asks for the one-line glossary
amendment. If the amendment is refused, the entry is removed from `ACTIONS` and R20.11 is recorded
as not implemented rather than implemented dishonestly.

**2. R8.12's attachment disposition makes R8.8's video element unplayable.** R8.8 requires an HTML
video element whose source is the authenticated attachment route. R8.12 requires
`Content-Disposition: attachment` on every attachment whose stored MIME type is outside the four
image types of R8.7, which includes the four video types of R8.8. Chromium and Firefox will not
play a media element whose response carries an attachment disposition; they download it. This
design follows R8.12 as written, so a video attachment renders a video element that downloads
rather than plays, and asks for R8.12 to be narrowed to "outside the four image types of criterion
7 and the four video types of criterion 8". The security property R8.12 exists for is preserved
without the disposition header for those four types, because the `Content-Type` is taken from the
server-side allow-list (never from the request), `X-Content-Type-Options: nosniff` is sent, and the
four video MIME types are not script-executable in a browser. Until the amendment lands, R8.8's
element is rendered and the limitation is stated on the page rather than hidden.

### If the product owner answers A1 with option (b)

A1 assumes option (a): Growth OS owns the listing rows and pushes approved listings outward. Under
option (b) the SaaS owns the rows and Growth OS mutates an approval column there. The design places
one adapter between storage and the approval core so that (b) changes the adapter and the interface
and nothing else:

```python
def reviewable_content(listing, documents, figures) -> dict[str, str]
```

Everything that reasons about listing content — the fingerprint, the compliance gate, the review
screen renderer, the publication payload — consumes that mapping and never reads the table
directly.

**Changes under (b):** `PUBLICATION_INTERFACE` and `_dispatch_publication` (a push of content
becomes an authenticated write of one approval column); `publication_payload` (it carries a
decision rather than a document); `strategy_listings` stops being the content of record and becomes
a local projection keyed by the SaaS listing identifier, so the ten reviewable columns become
read-through and `reviewable_content` reads them from a `SAAS_READONLY_DSN` view instead of the
local row; `set_reviewable_fields`, `add_document` and `add_figure` disappear with the creation and
editing surface (R17, R20.3); `listing_publications` records approval writes rather than content
pushes.

**Survives unchanged under (b):** `ACTIONS`, `check_action`, `available_actions`, `perform` and the
whole transition table (R19, R20, R27); `listing_decisions` and its append-only history (R22);
`fingerprint`, `canonicalise` and the fingerprint-match gate (R22.2, R22.6, R24.1) — now computed
over content read from the SaaS, which is exactly what makes "the approved content changed"
answerable in a world where somebody else owns the content; the self-approval refusal and the
second-admin rule (R21); the review queue and review screen (R23); the compliance gate at
submission and approval (R25); notifications and audit rows (R28).

Under option (c) — the SaaS owns submission, approval and the storefront — Requirements 17 to 25
and 27 to 28 are dropped with the module, as A1 already records.

---

## Architecture

### Component diagram

```mermaid
graph TD
    subgraph added["Added by this feature"]
        chat["app/chat.py<br/>groups · membership · capabilities<br/>messages · poll · search · retention"]
        mkt["app/marketplace.py<br/>listings · ACTIONS · fingerprint<br/>review queue · publication seam"]
        m16[("sql/016_chat.sql")]
        m17[("sql/017_marketplace.sql")]
    end

    subgraph edited["Existing, minimally edited"]
        navmod["nav.py<br/>+3 FIRST_PARTY entries, BADGES"]
        mainmod["main.py<br/>+2 include_router"]
        jobsreg["jobs._HANDLER_MODULES<br/>+chat, +marketplace"]
        safemod["safe.py<br/>+MARKETPLACE_API_TOKEN"]
        envex[".env.example<br/>+13 variables"]
    end

    subgraph composed["Existing, composed unchanged"]
        dbmod["db.py<br/>q · one · tx · tq · tone"]
        authmod["auth.py<br/>require_role · audit · current_user"]
        orgsmod["orgs.py<br/>require_org"]
        jobsmod["jobs.py<br/>enqueue · @handler · POST /jobs/run"]
        notifymod["notify.py<br/>notify · mentioned_user_ids"]
        storagemod["storage.py<br/>save_stream · open_stream"]
        compmod["compliance.py<br/>check"]
        uimod["ui.py<br/>admin_page · esc"]
    end

    pg[("PostgreSQL 16")]
    n8n["n8n workflow 16<br/>POST /jobs/run every 15 min"]
    saas["VyomQuant trading SaaS<br/>write API: does not exist"]

    chat --> dbmod
    chat --> authmod
    chat --> orgsmod
    chat --> jobsmod
    chat --> notifymod
    chat --> storagemod
    chat --> uimod
    mkt --> dbmod
    mkt --> authmod
    mkt --> orgsmod
    mkt --> jobsmod
    mkt --> notifymod
    mkt --> storagemod
    mkt --> compmod
    mkt --> uimod
    mainmod --> chat
    mainmod --> mkt
    jobsreg --> chat
    jobsreg --> mkt
    navmod --> chat
    navmod --> mkt
    uimod --> navmod
    dbmod --> pg
    m16 --> pg
    m17 --> pg
    n8n --> jobsmod
    mkt -.->|"PUBLICATION_INTERFACE<br/>zero implementations"| saas

    classDef new fill:#e8f4ff,stroke:#2a6ebb
    classDef touch fill:#fff6e5,stroke:#c98b00
    classDef gone stroke-dasharray: 5 5
    class chat,mkt,m16,m17 new
    class navmod,mainmod,jobsreg,safemod,envex touch
    class saas gone
```

### Import direction

`chat` and `marketplace` are leaves. They import `db`, `auth`, `common`, `orgs`, `jobs`, `notify`,
`storage`, `compliance` and `ui`; nothing existing imports them at module scope. `main.py` imports
both to mount their routers and `jobs.register_handlers()` imports them by name for their handlers,
both of which are deferred-or-terminal and so cannot close a cycle. `nav.py` references them only
by string key and href, never by import — the same discipline `nav` already keeps towards
`readiness`.

### Why two modules and not four

`chat.py` lands at roughly the size of `tasks.py` and `marketplace.py` at roughly the size of
`publishing.py`, which is the established unit in this repository: rules at the top of the file as
pure functions over rows, then reads, then writes, then job handlers, then routes, then renderers.
The alternative — splitting the rule core from the routes (`chat_rules.py` + `chat_routes.py`) —
buys testability this codebase already has, because the rule functions are pure and importable
either way, and costs two more entries in `jobs._HANDLER_MODULES` and two more import edges for a
reader to follow. One module per requirement module also keeps the mapping from
`tests/test_chat.py` to `app/chat.py` one-to-one, which is how every other module in the repository
is tested.

### Why two migration files and not one

`016_chat.sql` and `017_marketplace.sql`. The two table groups share no foreign key and no column;
the only thing they have in common is `organisations` and `users`, which both already exist. Two
files make a reviewer's diff legible and make a failure attributable by number, which matters more
than usual here because `migrate.run()` applies every file on every startup inside one
transaction: a syntax error in either aborts the whole startup, and the exception names the file it
came from only if the file is the unit. The counter-argument — one file is one fewer thing — loses
because the number is also the apply order, and apply order is the only sequencing this repository
has.

### The statement budget, and why it is a design output rather than an afterthought

`db.q` and `db.one` open, commit and close one connection per statement. That makes the number of
statements a page issues a first-class design constraint, not a performance detail, and it is what
makes R10.9 achievable. Budgets this design holds itself to:

| Surface | Statements | Notes |
| --- | --- | --- |
| `GET /admin/chat/{id}/updates` (the poll) | **exactly 2** | authorisation read, then the batch. Asserted by a test that counts `db.q`/`db.one` calls. |
| `GET /admin/chat/{id}` (group view) | 9 | group+membership+capabilities, message page, pins, member list, read positions, oversight summary, read-position upsert, chat badge, approvals badge |
| `GET /admin/marketplace/review` (queue) | 3 | queue rows with submission timestamps and resubmission counts, pending count for the badge, approvals badge |
| `POST` writes | 1 `tx()` connection | every multi-row write is one transaction (R29.14) |

Two further rules fall out of the connection-per-statement layer and are stated here because
getting either wrong is invisible until load:

- **Every route handler is a plain `def`, never `async def`.** `db` is blocking psycopg. FastAPI
  runs a sync handler in the anyio worker threadpool and an `async def` handler on the event loop;
  an `async def` poll handler would block the single worker's loop for the duration of its two
  queries and serialise every other request behind it. Every existing route in the repository is a
  plain `def`, and the poll endpoint in particular must stay one.
- **No read path opens a `tx()`.** `tx()` holds a connection for the length of a transaction. Reads
  take `q`/`one`, so a reader holds a connection for one statement and no longer.

### Capacity arithmetic for R10.4

25 open views at a 1.25-second target interval is 20 requests per second, each doing two short
indexed statements (expected 5-15 ms server-side). That is roughly 0.3-0.6 of one busy thread
against a default threadpool of 40, so an unrelated admin page is queued behind at most a few
milliseconds of poll work. The figures in R10.1 to R10.4 are measurement targets, and the design's
contribution is that the arithmetic leaves headroom rather than needing all of it: 2.0 s worst-case
poll wait plus 0.3 s p95 answer is 2.3 s against R10.1's 3 s.

---

## Components and Interfaces

### 1. The chat permission model, as data

R3 is the requirement with the most ways to be subtly wrong, so it is expressed as a table and one
function, in the shape `tasks.check_transition` established. The table is the only place an
authorisation rule is written; the function is the only place one is answered; the renderer derives
its controls from the function, so a button cannot appear for an action the handler refuses
(R3.15).

```python
# app/chat.py

GROUP_ROLES: tuple[str, ...] = ("owner", "administrator", "member")          # R3.1

#: Exactly four, and the only four (R3.3). The vocabulary is closed here, in the CHECK
#: constraint on chat_group_capabilities.capability, and nowhere else.
CAPABILITIES: tuple[str, ...] = (
    "manage_members", "manage_settings", "moderate_messages", "pin_messages")

CAPABILITY_LABEL = {
    "manage_members":    "Add and remove members",
    "manage_settings":   "Change the name and description",
    "moderate_messages": "Edit and remove other people's messages",
    "pin_messages":      "Pin and unpin messages",
}


@dataclass(frozen=True, slots=True)
class GroupAction:
    """One thing a user can try to do in a group, and what it takes."""

    key: str
    label: str
    #: The Group_Capability this action requires, or None for an action every Live_Member may
    #: perform (R3.9) or an action governed by owner_only / platform_owner.
    capability: str | None = None
    #: Reserved to the Group_Owner and conferrable by no capability grant (R3.4).
    owner_only: bool = False
    #: Reserved to a Platform_Owner, and the single exception to "platform rank grants no group
    #: capability" (R3.14, R4). An action with this set does not require live membership.
    platform_owner: bool = False
    #: Group_Status values in which the action is accepted. `active` only for everything that
    #: writes content (R5.4), wider for reads and for status changes themselves.
    statuses: frozenset[str] = frozenset({"active"})
    #: Minimum Platform_Role rank, from auth.ROLE_RANK. 2 for group creation (A8), 1 otherwise.
    min_rank: int = 1
    #: Refusal text keyed by the current Group_Status, where the status deserves its own
    #: sentence -- an archived group gets "this group is archived", not "you lack a capability".
    status_hint: dict[str, str] = field(default_factory=dict)


#: Every authorisation question in Module 1, as rows. A key absent from this table is not an
#: action, which is what makes "may I" a lookup rather than a chain of ifs across the handlers.
GROUP_ACTIONS: dict[str, GroupAction] = {
    # Participation: R3.9 grants these to every Live_Member regardless of role or capability.
    "post_message":     GroupAction("post_message", "Post", None),
    "upload_attachment": GroupAction("upload_attachment", "Attach a file", None),
    "react":            GroupAction("react", "React", None),
    "edit_own":         GroupAction("edit_own", "Edit", None),
    "delete_own":       GroupAction("delete_own", "Delete", None),
    "read":             GroupAction("read", "Open", None,
                                    statuses=frozenset({"active", "archived"})),
    "search":           GroupAction("search", "Search", None,
                                    statuses=frozenset({"active", "archived"})),
    # Capability-gated: R3.3 names exactly which capability each one needs.
    "add_member":       GroupAction("add_member", "Add member", "manage_members"),
    "remove_member":    GroupAction("remove_member", "Remove member", "manage_members"),
    "edit_settings":    GroupAction("edit_settings", "Edit group", "manage_settings"),
    "moderate_message": GroupAction("moderate_message", "Remove message",
                                    "moderate_messages"),
    "pin":              GroupAction("pin", "Pin", "pin_messages"),
    "unpin":            GroupAction("unpin", "Unpin", "pin_messages"),
    # Owner-reserved: R3.4. No capability grant confers any of these.
    "appoint_admin":    GroupAction("appoint_admin", "Make administrator", owner_only=True),
    "revoke_admin":     GroupAction("revoke_admin", "Revoke administrator", owner_only=True),
    "archive":          GroupAction("archive", "Archive group", owner_only=True),
    "unarchive":        GroupAction("unarchive", "Reopen group", owner_only=True,
                                    statuses=frozenset({"archived"})),           # R16.2
    "delete":           GroupAction("delete", "Delete group", owner_only=True,
                                    statuses=frozenset({"active", "archived"})),
    # Ownership transfer: owner-reserved AND policy-gated (R3.10, R3.11, A10).
    "transfer_ownership": GroupAction("transfer_ownership", "Transfer ownership",
                                      owner_only=True),
    # Platform owner oversight and recovery: R4, the single exception to R3.14.
    "oversight_list":   GroupAction("oversight_list", "All groups", platform_owner=True,
                                    statuses=frozenset({"active", "archived", "deleted"})),
    "oversight_read":   GroupAction("oversight_read", "Read group", platform_owner=True,
                                    statuses=frozenset({"active", "archived", "deleted"})),
    "reassign_owner":   GroupAction("reassign_owner", "Reassign owner", platform_owner=True,
                                    statuses=frozenset({"active", "archived"})),
    "restore":          GroupAction("restore", "Restore group", platform_owner=True,
                                    statuses=frozenset({"deleted"})),
}


@dataclass(frozen=True, slots=True)
class Decision:
    """The answer to one authorisation question, with the status the route should raise.

    `tasks.check_transition` returns `(bool, str)` and its callers always raise 403. Chat cannot:
    R3.18 requires 404 for a non-member, R3.7 requires 403 for a missing capability, R5.4
    requires 409 for an archived group and R2.7 requires 409 for the member cap. Folding those
    into one status would contradict the requirement that names the other one, so the status
    travels with the answer and a test asserts on both.
    """

    ok: bool
    status: int = 200
    message: str = ""
```

The three functions, and the rule each one owns:

```python
def capabilities_of(group: dict, membership: dict | None, user: dict) -> frozenset[str]:
    """The acting user's Group_Capability set for this group, at this moment (R3.14).

    Derived from the group role and the recorded grant for *this group alone*. Platform rank is
    not an input -- the parameter is present only so the Platform_Owner oversight set can be
    answered by the same function -- so an organisation `admin` who is a plain member of a group
    holds nothing (A9). A Group_Owner holds all four (R3.4).
    """


def check_group_action(group: dict, membership: dict | None, user: dict, action: str,
                       *, target_user_id: int | None = None, message: dict | None = None,
                       policy: "Policy" | None = None, reason: str = "",
                       live_member_count: int | None = None, pin_count: int | None = None
                       ) -> Decision:
    """Whether `user` may perform `action` in `group`. The single authorisation answer for
    Module 1.

    Order of refusal matters and is fixed, because two criteria can both be true and only one
    message is useful:

      1. tenant: group["org_id"] != user["org_id"]           -> 404 "No such group."   (R14.3)
      2. platform_owner actions: rank must be owner           -> 403 naming `owner`     (R4.7)
      3. live membership for everything else                  -> 404 "No such group."   (R3.18)
      4. group status outside action.statuses                 -> 409 / 404              (R5.4, R5.5)
      5. owner_only and user is not the Group_Owner           -> 403 naming the owner   (R3.8)
      6. ownership transfer while the policy flag is false    -> 403 naming the flag    (R3.11)
      7. capability absent from capabilities_of(...)          -> 403 naming it          (R3.7)
      8. action-specific preconditions: the target is a Live_Member of this group (R3.16), the
         target is not the acting owner (R3.16), the moderation reason is >= 10 characters
         (R7.2), the author window has not elapsed (R6.2, R6.9, R6.10), the live member count is
         below 200 (R2.7), the pin count is below 20 (R9.12), the Group_Owner is not the removal
         target or the leaver (R2.9, R3.2)
    """


def available_group_actions(group: dict, membership: dict | None, user: dict,
                            **ctx) -> list[GroupAction]:
    """The actions `user` may actually perform, for rendering controls (R3.15).

    Derived by calling `check_group_action` for every key in `GROUP_ACTIONS`, never from a
    parallel rule set. Counts and policy are passed through `ctx` so the renderer's dozen
    questions cost no extra statements.
    """
```

The route entry point ties the three together so no handler re-derives anything:

```python
def require_group(group_id: int, user: dict, action: str, **ctx) -> tuple[dict, dict | None]:
    """Resolve the group and the membership, check the action, or raise.

    Two statements at most: one for the group-and-membership-and-capabilities read, one for a
    count the action needs. Returns the rows so the handler does not read them again.
    """
```

`membership()` is the one read behind all of it, and it is deliberately a single statement so the
poll endpoint can afford it:

```python
def membership(group_id: int, user_id: int, org_id: int) -> dict | None:
    """The group, this user's membership and this user's capabilities, in one statement.

    SELECT g.id AS group_id, g.org_id, g.name, g.status, g.owner_user_id, g.deleted_at,
           m.user_id, m.group_role, m.ended_at,
           coalesce((SELECT array_agg(c.capability ORDER BY c.capability)
                       FROM chat_group_capabilities c
                      WHERE c.group_id = m.group_id AND c.user_id = m.user_id),
                    '{}'::text[]) AS capabilities
      FROM chat_groups g
      LEFT JOIN chat_group_members m ON m.group_id = g.id AND m.user_id = %s
     WHERE g.id = %s AND g.org_id = %s

    A LEFT JOIN rather than an inner one, so a non-member resolves the group (needed to tell a
    Platform_Owner's oversight read from a stranger's probe) while `m.user_id IS NULL` is the
    non-membership that criterion 3 of check_group_action turns into 404.
    """
```

### 2. The chat polling design (R10)

**Endpoint.** `GET /admin/chat/{group_id}/updates?after={message_id}`, guarded by
`auth.require_role("viewer")` (R14.7), returning an **HTML fragment** rather than JSON:

```html
<div class="chat-batch" data-last-id="10427">
  <article class="msg" id="m-10426">…</article>
  <article class="msg" id="m-10427">…</article>
</div>
```

HTML rather than JSON because the no-script path and the polling path must render identically or
they will drift, and because R30.5 requires every body, name and file name to be escaped before it
enters a response — with JSON the escaping would move into the browser, which is where
`ui.esc` is not. The fragment is produced by the same `_render_message()` the full page uses. The
response carries `Cache-Control: no-store`, and the next cursor is the `data-last-id` attribute on
the fragment root, so the cursor travels in the body rather than in a header that could be
stripped by a proxy.

**The cursor is an exclusive lower bound on `chat_messages.id`** (R10.8). The query is the whole
mechanism:

```sql
SELECT m.id, m.author_id, u.name AS author_name, m.created_at, m.reply_to_id,
       m.edited_at, m.deleted_at, m.removed_at, m.purged_at,
       <BODY_SQL> AS body,
       (SELECT json_agg(json_build_object('id', a.id, 'filename', a.filename,
                                          'mime', a.mime, 'bytes', a.bytes) ORDER BY a.seq)
          FROM chat_attachments a
         WHERE a.message_id = m.id AND a.purged_at IS NULL)         AS files,
       (SELECT json_agg(json_build_object('k', r.reaction_key, 'n', r.n))
          FROM (SELECT reaction_key, count(*) AS n FROM chat_reactions
                 WHERE message_id = m.id GROUP BY reaction_key ORDER BY reaction_key) r) AS reactions
  FROM chat_messages m JOIN users u ON u.id = m.author_id
 WHERE m.group_id = %s AND m.org_id = %s AND m.id > %s
 ORDER BY m.id
 LIMIT 200;
```

**The index behind the ≤300 ms p95 criterion (R10.3)** is

```sql
CREATE INDEX IF NOT EXISTS idx_chat_messages_group_cursor ON chat_messages (group_id, id);
```

and the reason it meets the figure in a 10,000-message group is that the group's size never enters
the cost: the index scan is positioned at `(group_id, after_id)` and walks forward at most 200
entries, so the work is bounded by the page size rather than by the history. The two correlated
subqueries are index lookups on `chat_attachments(message_id, seq)` and
`chat_reactions(message_id, …)` for at most 200 parents, and they are subqueries rather than a
second round trip because `db.q` is a connection per statement and an N+1 here would be 200
connections — the same reasoning `tasks.task_timeline` records.

**Why an id cursor is sound, and the one thing that makes it sound.** `BIGSERIAL` allocates an id
before commit, so two concurrent inserts can commit out of id order: a reader that advances its
cursor to the higher id would never see the lower one. That is a real hole in id-cursor polling and
it is closed by serialising inserts per group — `post_message` takes
`SELECT id FROM chat_groups WHERE id = %s AND org_id = %s FOR UPDATE` as the first statement of its
transaction, so within one group ids are allocated and committed in the same order. The cost is a
row lock held for one short transaction; at R15.1's 20-messages-per-minute ceiling the contention
is immaterial, and the same lock is already needed for the 200-member and 20-pin caps. The
alternative considered was a timestamp cursor with an overlap window and client-side
de-duplication, rejected because it either re-sends messages (contradicting R10.8's "each Message
at most once per Group_View") or needs client state the no-script path cannot keep.

**The inline script**, which is the whole client (R30.2):

```javascript
// interval: elapsed + max(1000, 1250 - elapsed), so the gap between server receipt
// timestamps stays inside R10.2's 1-2s band while the server meets R10.3.
let cursor = Number(root.dataset.lastId), fails = 0, lastActivity = Date.now(), timer = null;
async function tick() {
  const started = Date.now();
  const ctl = new AbortController();
  const bail = setTimeout(() => ctl.abort(), 10000);          // R10.6: 10s is a failure
  try {
    const r = await fetch(url + '?after=' + cursor, {signal: ctl.signal, headers: {...}});
    if (!r.ok) throw new Error(r.status);
    const html = (await r.text()).trim();
    if (html) { list.insertAdjacentHTML('beforeend', html); cursor = Number(…dataset.lastId); }
    fails = 0;
  } catch (e) {
    if (++fails >= 3) return stop('Refresh');                 // R10.6
  } finally { clearTimeout(bail); }
  if (Date.now() - lastActivity > 600000) return stop('Resume updates');   // R10.5
  timer = setTimeout(tick, Math.max(1000, 1250 - (Date.now() - started)));
}
```

- **Idle stop (R10.5).** `pointerdown`, `keydown`, `scroll`, `focus` and the submit handler each set
  `lastActivity`. After 600 s with none, the chain stops and a `Resume updates` button replaces it.
- **Failure stop (R10.6).** Three consecutive non-2xx responses or 10-second aborts stop the chain,
  leave every rendered message in place (nothing is removed from the DOM on failure) and render
  `Refresh`.
- **Resume (R10.10).** The button restarts `tick()` with the cursor held at the moment of the stop,
  so the first request after a resume returns everything newer than that cursor.
- **No script (R10.11, R30.3).** The `<script>` block is the only thing that references the updates
  endpoint. Without it the page renders the messages present at load, and a
  `<a class="btn" href="/admin/chat/{id}">Reload this group</a>` control is rendered
  unconditionally, so it is the visible path when the script does not run and a harmless duplicate
  when it does. Every write — post, reply, reaction, upload, and every group management action — is
  a plain `<form method=post>` whose handler redirects back with 303.

**How R10.9's zero-held-connections property is achieved.** Four facts, each checkable:

1. `db.q` and `db.one` close their connection at the end of each statement, and the poll handler
   calls them exactly twice. There is no pool, so there is nothing to keep warm.
2. The poll handler opens no `tx()`. Only writes do.
3. There is no `LISTEN`, no `NOTIFY`, no `StreamingResponse` and no `EventSourceResponse` anywhere
   in `chat.py`. The absence is asserted by a test that greps the module's source for those
   tokens — cheap, and it fails the day somebody adds an event stream for the best of reasons.
4. The handler makes no outbound HTTP call, so nothing holds the request slot either.

**How it is measured.** From a second connection, while N views poll, at a moment with no request
in flight:

```sql
SELECT count(*) FROM pg_stat_activity
 WHERE datname = current_database() AND backend_type = 'client backend'
   AND pid <> pg_backend_pid();
```

The expected value is 0, and the test form is: drive K poll cycles against a group, sleep past the
poll interval, sample, and assert zero. No code change is needed to make this measurable, which is
the point of choosing a bound that the existing data layer already satisfies.

### 3. `app/chat.py` — public surface

Signatures, with the requirement each satisfies. Every write that touches more than one row runs
inside one `db.tx()` (R29.14); every read and write carries `org_id` from `orgs.require_org()` in
the predicate (R14.1, R14.4).

```python
# ---------------- configuration (R6.8, R15.8, A6, A7) ----------------
EDIT_WINDOW_S  = int(os.getenv("CHAT_EDIT_WINDOW_SECONDS", "900"))      # 0..86400
DELETE_WINDOW_S = int(os.getenv("CHAT_DELETE_WINDOW_SECONDS", "900"))   # 0..86400
POLL_INTERVAL_MS = int(os.getenv("CHAT_POLL_INTERVAL_MS", "1250"))      # clamped to 1000..2000
IDLE_STOP_S    = int(os.getenv("CHAT_IDLE_STOP_SECONDS", "600"))
LIMITS: dict[str, Limit] = {...}     # the six limits of R15.1-R15.6, each from its own env var
MESSAGE_PAGE = 100                   # R5.8
UPDATE_PAGE  = 200                   # R10.3
MAX_ATTACHMENTS_PER_MESSAGE = 5      # R8.5
MAX_LIVE_MEMBERS = 200               # R2.7
MAX_PINS = 20                        # R9.12
REACTION_KEYS = ("up", "down", "heart", "celebrate", "eyes", "question")   # R9.6
DELETION_GRACE_DAYS = 30             # A7, R4.5

@dataclass(frozen=True, slots=True)
class Policy:                        # R3.12, R16.5; publishing.policy's shape
    ownership_transfer: bool         # false for a missing organisation row, the strictest value
    retention_days: int              # 365 default, 30..3650

def policy(org_id: int) -> Policy

# ---------------- reads ----------------
def get_group(group_id: int, org_id: int) -> dict | None                        # R14.4
def membership(group_id: int, user_id: int, org_id: int) -> dict | None         # §1
def list_groups(org_id: int, user_id: int) -> list[dict]                        # R1.9, R1.10
def oversight_groups(org_id: int) -> list[dict]                                 # R4.1
def messages_page(group_id: int, org_id: int, *, before_id: int | None = None,
                  limit: int = MESSAGE_PAGE, may_read_removed: bool = False) -> list[dict]
                                                                                # R5.7, R5.8
def messages_since(group_id: int, org_id: int, after_id: int, *,
                   limit: int = UPDATE_PAGE, may_read_removed: bool = False) -> list[dict]
                                                                                # R10.3, R10.8
def thread(root_id: int, group_id: int, org_id: int) -> list[dict]              # R9.3, A5
def thread_counts(message_ids: list[int], org_id: int) -> dict[int, int]        # R9.4
def pins(group_id: int, org_id: int) -> list[dict]                              # R9.11
def member_list(group_id: int, org_id: int) -> list[dict]                       # R2.10
def read_positions(group_id: int, org_id: int) -> list[dict]                    # R11.6, R11.7
def reader_counts(messages: list[dict], positions: list[dict]) -> dict[int, list[str]]
                                                                                # R11.6, A4
def unread_counts(user_id: int, org_id: int) -> dict[int, int]                  # R11.3
def unread_total(user_id: int, org_id: int) -> int                              # R11.4, R11.9
def oversight_summary(group_id: int, org_id: int) -> dict                       # R4.3
def search_messages(user: dict, org_id: int, query: str, *, group_id: int | None = None,
                    limit: int = 50, offset: int = 0) -> list[dict]             # R13
BODY_SQL: str                                                                   # R6.6, R7.1, R16.7
def visible_body(message: dict, *, may_read_removed: bool) -> str | None        # the Python twin

# ---------------- writes ----------------
def create_group(*, org_id: int, creator: dict, name: str,
                 description: str = "") -> dict                                 # R1.1-R1.6, A8
def update_group_settings(group_id: int, user: dict, *, name: str | None = None,
                          description: str | None = None) -> dict               # R1.7, R1.8
def add_member(group_id: int, user: dict, target_user_id: int) -> dict          # R2.1-R2.3, R2.7
def remove_member(group_id: int, user: dict, target_user_id: int) -> dict       # R2.4
def leave_group(group_id: int, user: dict) -> dict                             # R2.8, R2.9
def appoint_administrator(group_id: int, user: dict, target_user_id: int,
                          capabilities: Iterable[str]) -> dict                  # R3.5
def set_capabilities(group_id: int, user: dict, target_user_id: int,
                     capabilities: Iterable[str]) -> dict                       # R3.6, R3.17
def set_owner(c, group_id: int, org_id: int, new_owner_id: int,
              previous_owner_id: int) -> None                                   # R3.13 (sole writer)
def transfer_ownership(group_id: int, user: dict, target_user_id: int) -> dict  # R3.10, R3.11
def reassign_owner(group_id: int, platform_owner: dict, target_user_id: int) -> dict  # R4.4
def set_group_status(group_id: int, user: dict, status: str) -> dict            # R16.1-R16.3
def restore_group(group_id: int, platform_owner: dict) -> dict                 # R4.5
def record_oversight_read(group_id: int, platform_owner: dict) -> None         # R4.2
def post_message(group_id: int, user: dict, *, body: str, reply_to_id: int | None = None,
                 uploads: Sequence[UploadFile] = ()) -> dict                    # R5.1-R5.3, R8, R9.1
def edit_message(message_id: int, user: dict, *, body: str) -> dict             # R6.1-R6.4
def delete_message(message_id: int, user: dict) -> dict                         # R6.5, R6.6
def moderate_message(message_id: int, user: dict, *, reason: str) -> dict       # R7.1-R7.4
def toggle_reaction(message_id: int, user: dict, reaction_key: str) -> dict     # R9.6-R9.9
def set_pin(message_id: int, user: dict, *, pinned: bool) -> dict               # R9.11-R9.13
def advance_read_position(group_id: int, user_id: int, org_id: int,
                          last_message_id: int) -> int                          # R11.1, R11.2
def check_limit(user: dict, org_id: int, name: str, *, group_id: int | None = None,
                body: str = "") -> None                                         # R15 (raises 429)

# ---------------- background work (R29.7) ----------------
@jobs.handler("chat_retention_sweep")
def retention_sweep_job(job: dict) -> dict                                      # R16.4, R16.7-R16.9
@jobs.handler("chat_activity_digest")
def activity_digest_job(job: dict) -> dict                                      # R12.7
def seed_chat_jobs() -> None    # one dated idempotency key per day, from the lifespan
```

Three details in that list that are decisions rather than plumbing:

**`set_owner` is the only writer of ownership, and it takes a connection.** Taking `c` rather than
opening its own means every caller — transfer (R3.10), platform-owner reassignment (R4.4) and group
creation — writes the new owner, the demotion of the previous owner to `administrator` with all four
capabilities (R3.13), the capability rows and the audit row in one transaction. Two writers of a
"exactly one owner" rule is how a group ends up with two.

**`advance_read_position` is monotonic.** `last_read_message_id = GREATEST(excluded.…, existing.…)`
in the `ON CONFLICT` clause. R11.2 says advance; a page load from a stale tab would otherwise move
the position backwards and resurrect read messages as unread.

**`check_limit` counts the rows themselves, not a counter.** Each of the six limits in R15 is one
indexed count over `chat_messages`, `chat_attachments`, `chat_groups` or `chat_group_members`
(which is why that table carries `added_by` and `added_at`). No counter table, so a restart loses
nothing and R30.8's "derive at request time" holds. R15.9's "at most one audit row per user, limit
and hour" is a read-then-write through `auth.audit` (R29.10 requires that writer), so two
simultaneous refusals can produce two rows in one hour; one extra audit row is the right direction
for that race to fail in.

### 4. Chat body masking: one rule, two languages

Three different things make a body unreadable and they are not the same thing, so they are three
columns rather than one status (R6.6, R7.1, R7.6, R16.7):

| Column set | Written by | Body survives? | Who may read it |
| --- | --- | --- | --- |
| `deleted_at`, `deleted_by` | the author, inside the delete window | no — `body` is set to `''` in the same statement | nobody; R6.6 excludes it from every view, so retaining text no reader may see would be storing data with no reader |
| `removed_at`, `removed_by`, `removal_reason` | a holder of `moderate_messages` | yes | the Group_Owner, the moderating administrator and a Platform_Owner (R7.6), with the Platform_Owner read audited under R4.2 |
| `purged_at` | the Retention_Sweep | no — `body` and every revision body are emptied | nobody (R16.7) |

The read layer has one expression and one Python twin, declared next to each other the way
`tasks.OVERDUE_SQL` and `tasks.is_overdue` are, with a property asserting they agree:

```python
#: The only place a body is masked. Every read that returns a body uses it; `may_read_removed` is
#: a bound boolean the caller computes once per request from the group row and the membership.
BODY_SQL = """
CASE WHEN m.purged_at  IS NOT NULL THEN NULL
     WHEN m.deleted_at IS NOT NULL THEN NULL
     WHEN m.removed_at IS NOT NULL AND NOT %s THEN NULL
     ELSE m.body END"""

def visible_body(message: dict, *, may_read_removed: bool) -> str | None: ...

def may_read_removed(group: dict, membership: dict | None, user: dict) -> bool:
    """R7.6: the Group_Owner, the moderator who removed it, and a Platform_Owner."""
```

A `NULL` body is what the renderer turns into the placeholder each requirement asks for: the author
name and deletion timestamp (R6.6), the removal and its timestamp (R7.1), the retention marker
(R16.7), or the reply-excerpt placeholder when the *referenced* message is gone (R9.5).

### 5. Chat search (R13)

One statement, parameterised, with the membership predicate as a subquery so the tenant and
group-membership rules cannot be forgotten at a call site:

```sql
SELECT m.id, m.group_id, g.name AS group_name, u.name AS author_name, m.created_at,
       substring(m.body from 1 for 200) AS excerpt
  FROM chat_messages m
  JOIN chat_groups g ON g.id = m.group_id
  JOIN users u ON u.id = m.author_id
 WHERE m.org_id = %s
   AND m.deleted_at IS NULL AND m.removed_at IS NULL AND m.purged_at IS NULL   -- R13.3
   AND m.group_id IN (SELECT group_id FROM chat_group_members
                       WHERE user_id = %s AND ended_at IS NULL)                -- R13.1
   AND (m.group_id = %s OR %s)                                                 -- R13.7 group filter
   AND (m.body ILIKE %s ESCAPE '\'
        OR EXISTS (SELECT 1 FROM chat_attachments a
                    WHERE a.message_id = m.id AND a.purged_at IS NULL
                      AND a.filename ILIKE %s ESCAPE '\'))                     -- R13.2
 ORDER BY m.created_at DESC, m.id DESC
 LIMIT %s OFFSET %s;                                                           -- R13.5
```

The needle is escaped with `tasks._like_escape`'s rule so a typed `%` is searched for rather than
interpreted. The indexes that make R13.4's figure reachable at a million messages are trigram GIN
indexes on `chat_messages.body` and `chat_attachments.filename`, because a leading-wildcard `ILIKE`
cannot use a btree. The honest limit, recorded rather than buried: **a trigram index needs three
characters, and R13.9 sets the minimum at two.** A two-character query therefore runs without index
support and R13.4's p95 is not reachable for it; the `LIMIT 50` lets PostgreSQL stop early when
matches are common, so the pathological case is a rare two-gram over a large organisation. The
mitigation if that case matters in practice is to require a group filter below three characters,
which is a product decision and is listed as an open question rather than taken here.

`pg_trgm` is a PostgreSQL contrib extension shipped with the `postgres:16` image, not a Python
package, so R29.6 is untouched. It needs superuser to create, which `growth-api` currently is
(NG3); the migration therefore creates it defensively and the indexes only if it exists, so a
cluster where it cannot be created starts normally with a slower search rather than failing to
start at all.

### 6. Chat notifications (R12)

Every chat notification goes through `notify.notify` in the existing `chat` category (R29.8) with a
`dedupe_key` naming the fact rather than the attempt (R12.6), and `notify` suffixes the key per
recipient so "at most once" means at most once per person.

| Kind | Audience | `dedupe_key` | Requirement |
| --- | --- | --- | --- |
| `chat_mention` | mentioned Live_Members, excluding the author | `chat_mention:{message_id}` | R12.1, R12.2 |
| `chat_broadcast` | every Live_Member, excluding the author, only when the poster is the Group_Owner or a Group_Administrator | `chat_broadcast:{message_id}` | R12.4, R12.5 |
| `chat_activity` | members with unread messages whose newest unread is ≥10 minutes old | `chat_activity:{group_id}:{floor(epoch/3600)}` | R12.7 |
| `chat_added` | the added user | `chat_added:{group_id}:{user_id}:{membership_id}` | R2.3 |
| `chat_moderated` | the message author | `chat_moderated:{message_id}` | R7.3 |
| `chat_ownership` | both the old and the new owner | `chat_owner:{group_id}:{decision_at}` | R3.13, R4.4 |

Mentions resolve through `notify.mentioned_user_ids(body, org_id)` — organisation-scoped and
active-users-only already (R12.2). A mention that resolves to an active user who is *not* a
Live_Member produces no notification and a rendered hint instead (R12.3), which is why
`post_message` returns `{"message": row, "hints": [...]}` and the route carries the hints into the
303 redirect's flash parameter. `@all` from a plain member is rendered as text with a hint naming
who may use it (R12.5), so the token is never silently swallowed.

The body is excluded from the email path by construction (A12, R12.8): the notification `body` for
every chat kind is assembled from the group name, the author display name and a count, and
`notify._send_email` sends exactly `notifications.title` and `notifications.body`. There is no code
path that puts message text in either, and a property test asserts that for generated message
bodies no chat notification row contains a substring of the body.

### 7. The marketplace state machine, as data

One declared table, keyed by **action** rather than by `(from, to)`. `tasks.TRANSITIONS` keys by
the status pair because its actions are one-to-one with pairs; marketplace actions are not —
`archive` is reachable by the creator from three statuses and by a reviewer from two others with a
different actor rule, and `publish` and `reassign_creator` change no status at all. Keying by
action keeps R20.13's "one declared transition table" literally true while letting the actor,
the note minimum and the preconditions differ per action.

```python
# app/marketplace.py

STATUSES: tuple[str, ...] = ("draft", "pending_review", "changes_requested", "approved",
                             "rejected", "published", "suspended", "archived")      # R19.1
STATUS_LABEL = {"draft": "Draft", "pending_review": "Awaiting review",
                "changes_requested": "Changes requested", "approved": "Approved",
                "rejected": "Rejected", "published": "Published",
                "suspended": "Suspended", "archived": "Archived"}                   # R19.2
PUBLICLY_VISIBLE: frozenset[str] = frozenset({"published"})                         # R19.3
TERMINAL: frozenset[str] = frozenset({"archived"})                                  # R19.4
EDITABLE: frozenset[str] = frozenset({"draft", "changes_requested"})                # R20.3, R20.4

ACTOR_CREATOR = "creator"              # the Listing_Creator, rank >= 2 (R21.6)
ACTOR_REVIEWER = "reviewer"            # rank >= 4, not the Listing_Creator (R21.1, R21.4)
ACTOR_EITHER = "creator_or_reviewer"   # R20.12
ACTOR_PLATFORM_OWNER = "platform_owner"
ACTOR_SYSTEM = "system"                # only a job handler, never a request


@dataclass(frozen=True, slots=True)
class Action:
    key: str
    label: str
    from_statuses: frozenset[str]
    to_status: str | None              # None: the action changes no Listing_Status
    actor: str
    kind: str | None                   # the Decision_Kind appended (R22.1)
    min_note_chars: int = 0            # R20.9
    forbids_self_review: bool = False  # R21.1, and no owner exemption (A14)
    requires_second_admin: bool = False  # R21.3
    requires_required_fields: bool = False  # R20.1, R20.2
    runs_compliance: bool = False      # R25.1, R25.8
    requires_fingerprint_match: bool = False  # R22.6, R24.1
    enqueues: str | None = None        # a Job_Queue kind, for the publication seam
    #: Refusal text for a status outside `from_statuses` that deserves its own sentence. R27.7
    #: is the case: archiving a published Listing must say "suspend it first", not "a published
    #: listing cannot be archived".
    status_hint: dict[str, str] = field(default_factory=dict)


ACTIONS: dict[str, Action] = {
  "submit":            Action("submit", "Submit for review", frozenset({"draft"}),
                              "pending_review", ACTOR_CREATOR, "submitted",
                              requires_required_fields=True, runs_compliance=True),
  "resubmit":          Action("resubmit", "Resubmit", frozenset({"changes_requested"}),
                              "pending_review", ACTOR_CREATOR, "resubmitted",
                              requires_required_fields=True, runs_compliance=True),
  "approve":           Action("approve", "Approve", frozenset({"pending_review"}),
                              "approved", ACTOR_REVIEWER, "approved",
                              forbids_self_review=True, requires_second_admin=True,
                              runs_compliance=True),
  "request_changes":   Action("request_changes", "Request changes",
                              frozenset({"pending_review"}), "changes_requested",
                              ACTOR_REVIEWER, "changes_requested", min_note_chars=20,
                              forbids_self_review=True, requires_second_admin=True),
  "reject":            Action("reject", "Reject", frozenset({"pending_review"}), "rejected",
                              ACTOR_REVIEWER, "rejected", min_note_chars=20,
                              forbids_self_review=True, requires_second_admin=True),
  "reopen":            Action("reopen", "Reopen", frozenset({"rejected"}), "draft",
                              ACTOR_CREATOR, "reopened"),          # amendment 1 above
  "withdraw_approval": Action("withdraw_approval", "Withdraw for changes",
                              frozenset({"approved"}), "draft", ACTOR_EITHER,
                              "approval_revoked"),
  "publish":           Action("publish", "Publish", frozenset({"approved"}), None,
                              ACTOR_REVIEWER, None, requires_fingerprint_match=True,
                              enqueues="listing_publish"),
  "confirm_published": Action("confirm_published", "Publication confirmed",
                              frozenset({"approved"}), "published", ACTOR_SYSTEM, "published",
                              requires_fingerprint_match=True),
  "suspend":           Action("suspend", "Suspend", frozenset({"published"}), "suspended",
                              ACTOR_REVIEWER, "suspended", min_note_chars=20,
                              enqueues="listing_withdraw"),
  "restore":           Action("restore", "Restore", frozenset({"suspended"}), "approved",
                              ACTOR_REVIEWER, "restored"),
  "archive":           Action("archive", "Archive",
                              frozenset({"draft", "changes_requested", "rejected"}),
                              "archived", ACTOR_CREATOR, "archived",
                              status_hint={"published": "Suspend this listing before archiving "
                                                        "it, so it is withdrawn from public "
                                                        "view first."}),
  "archive_reviewed":  Action("archive_reviewed", "Archive",
                              frozenset({"approved", "suspended"}), "archived",
                              ACTOR_REVIEWER, "archived",
                              status_hint={"published": "Suspend this listing before archiving "
                                                        "it, so it is withdrawn from public "
                                                        "view first."}),
  "reassign_creator":  Action("reassign_creator", "Reassign creator",
                              frozenset(STATUSES) - TERMINAL, None, ACTOR_PLATFORM_OWNER,
                              "creator_reassigned"),
}
```

The functions over it:

```python
def check_action(listing: dict, action: str, user: dict, *, note: str = "",
                 content: dict[str, str] | None = None) -> Decision:
    """Whether `user` may perform `action` on `listing`. The single authorisation answer for
    Module 2 (R20.13, R20.14).

    Refusal order, fixed because more than one can be true and only one message helps:

      1. unknown action key                                  -> 400
      2. listing["org_id"] != user["org_id"]                 -> 404 "No such listing."  (R24.6)
      3. rank below the actor's floor                        -> 403 naming the role  (R21.4-R21.6)
      4. the acting user is the Listing_Creator and the action forbids self-review:
           no other active admin in the organisation         -> 409 naming the second account (R21.3)
           another admin exists                              -> 403 naming the rule       (R21.1)
         The order matters: both criteria are true in a one-admin organisation and R21.3's
         message is the one that tells the reader what to do about it.
      5. actor is ACTOR_CREATOR and user is not the creator  -> 403 naming the creator (R20.5)
      6. current status outside from_statuses                -> 409, status_hint first  (R20.14, R27.7)
      7. note shorter than min_note_chars                    -> 400 with R20.9's exact text
      8. requires_required_fields and one is absent          -> 400 naming each one      (R20.2)
      9. runs_compliance and the stored result is stale or blocking -> 400 naming the rule keys (R25.2)
     10. requires_fingerprint_match and the fingerprint moved -> 409 naming the change    (R22.6)
    """


def available_actions(listing: dict, user: dict) -> list[Action]:
    """The actions this user may perform, for rendering controls (R20.13, R21.8, R23.4).

    Derived from `check_action`, with `note="x" * min_note_chars` substituted so a note-bearing
    action is offered and its note collected by the form, exactly as `tasks.available_transitions`
    does.
    """


def perform(listing_id: int, action: str, user: dict, *, note: str = "",
            external_listing_id: str | None = None, mode: str = "individual",
            bulk_of: int | None = None) -> dict:
    """Apply one action atomically: the status change, the Review_Decision, the notification
    enqueue and the audit row, inside one db.tx() (R29.14).

    The concurrency gate is the claiming UPDATE (R20.15):

        UPDATE strategy_listings SET status = %s, updated_at = now()
         WHERE id = %s AND org_id = %s AND status = %s      -- the status read a moment ago
     RETURNING *

    A second concurrent decision changes no row; `perform` then re-reads the status inside the
    same transaction and raises 409 naming what it found at write time. For an action whose
    `to_status` is None the UPDATE is omitted and the guard becomes a `SELECT ... FOR UPDATE` over
    the same predicate, so a publish enqueue cannot race an approval revocation.
    """
```

Bulk decisions reuse `publishing.approve`'s shape exactly: `mode='bulk'` writes one parent
`listing_decisions` row with a null `listing_id`-specific note and the count, then one child row
per listing carrying `bulk_of = parent.id`, so "one person approved nine listings after reading
them once" stays distinguishable from nine individual reviews (R28.8). A listing the bulk cannot
act on is reported and skipped rather than failing the batch.

### 8. The Content_Fingerprint (R22.2)

```python
FINGERPRINT_VERSION = "v1"

#: The declared field order R22.2 requires. Changing this list, or `canonicalise`, invalidates
#: every fingerprint recorded against an approval, which is why the version tag is part of the
#: digest input: a v2 listing can never accidentally compare equal to a v1 approval, so the
#: consequence of a change is "every approved listing needs a fresh review", stated rather than
#: discovered.
REVIEWABLE_FIELDS: tuple[str, ...] = (
    "strategy_name", "summary", "creator_info", "methodology", "performance_figures",
    "backtesting_info", "risk_info", "supporting_documents", "pricing", "disclaimer")

REQUIRED_FIELDS: tuple[str, ...] = (
    "strategy_name", "summary", "creator_info", "methodology", "risk_info", "pricing",
    "disclaimer")                                                                 # R20.1, R20.2

#: The subset that becomes publicly visible and therefore goes through the Compliance_Gate.
PUBLIC_TEXT_FIELDS: tuple[str, ...] = (
    "strategy_name", "summary", "creator_info", "methodology", "backtesting_info",
    "risk_info", "disclaimer")                                                    # R25.1


def canonicalise(value: str) -> str:
    """Remove formatting that carries no meaning, and nothing else.

      NFC normalise; CRLF -> LF; strip trailing whitespace on each line; strip leading and
      trailing blank lines; collapse three or more consecutive newlines to two.

    Deliberately conservative: paragraph breaks survive, because a reviewer read paragraphs. What
    does not survive is a trailing space, a Windows line ending and a decorative run of blank
    lines, none of which a reviewer noticed and any of which would otherwise invalidate an
    approval on a re-save.
    """


def reviewable_content(listing: dict, documents: list[dict],
                       figures: list[dict]) -> dict[str, str]:
    """The ten Reviewable_Field_Set values as canonical strings. The A1 hinge (see Overview).

      performance_figures / backtesting figures: each figure rendered as
        "{kind}|{source}|{period_start}|{period_end}|{scope}|{metric}|{value_text}",
        the list sorted ascending, so re-ordering the rows does not move the fingerprint but
        changing, adding or removing one does.
      supporting_documents: "{sha256}|{filename}" per document, sorted ascending. The digest
        catches replaced bytes and the name catches a rename, because a reviewer read both.
      pricing: "{amount_minor}|{CURRENCY}|{billing_period}" with the code upper-cased.
    """


def fingerprint(content: dict[str, str]) -> str:
    """SHA-256 over the declared field order, length-framed.

        payload = FINGERPRINT_VERSION
        for index, name in enumerate(REVIEWABLE_FIELDS):
            value = content[name]
            payload += f"\\x1e{index}:{name}:{len(value.encode())}:" + value
        return hashlib.sha256(payload.encode()).hexdigest()

    Length-prefixed rather than separator-joined: a value that itself contains the separator
    would otherwise let two different listings frame to the same bytes, which is the one way a
    content-addressed approval gate can be defeated without touching the database.
    """
```

**Where it is computed.** Nowhere persistently on the listing row. It is derived at four moments,
always from rows read in that same request or job:

1. at **submission** and **resubmission**, stored on the `listing_decisions` row (R22.1);
2. at **approval**, stored on the `approved` decision row — this is the value every later check
   compares against (R20.6);
3. when the **publish** action is taken, compared with the approved decision's value before the
   job is enqueued (R22.6);
4. inside the **publication job**, compared again before anything is transmitted (R24.1), because
   content can move between the enqueue and the run.

Storing it as a column on `strategy_listings` was considered and rejected: a derived column needs a
writer on every path that touches any of the ten fields, including the documents and figures child
tables, and the first writer anybody forgets is the one that leaves an approval looking valid
against changed content. Deriving it means a forgotten writer cannot exist. The cost is one extra
statement at four moments and a digest over a few kilobytes, which is nothing next to the
guarantee.

**R25.8 becomes a comparison rather than a promise** by storing the fingerprint *with* the
compliance result:

```python
# strategy_listings.compliance JSONB
{"at": "2026-01-07T09:12:44Z", "fingerprint": "9f2c…", "fields": {"summary": {...}, ...}}

def compliance_is_current(listing: dict, content: dict[str, str]) -> bool:
    """R25.8: the stored gate result belongs to the content that is in front of the reviewer."""
    stored = (listing["compliance"] or {}).get("fingerprint")
    return bool(stored) and stored == fingerprint(content)
```

so an edit after a gate run makes the stored result stale by arithmetic, and `check_action` refuses
the approval until the gate has run again. No approval can be recorded against text the gate has
not seen.

**How the gate is run over seven fields without seven disclaimers.** `compliance.check` appends the
ASCI disclaimer when `channel in PUBLIC_CHANNELS and kind in ("content", "ad")`. Running that over
every public field would append seven copies. So the blocking and warning rules run over every
field with `kind="listing_field"` (no append), and one additional run over the `disclaimer` field
with `kind="content"` carries the ASCI obligation and its `fixed_text` is persisted there (R25.3,
R25.4). The alternative — concatenating all seven and checking once — produces a corrected blob
with nowhere to store it. Nothing is weakened: every blocking pattern runs over every public field.

### 9. `app/marketplace.py` — public surface

```python
# ---------------- field bounds, enforced in SQL and named in Python (R17.4, R17.6) ----------
FIELD_BOUNDS: dict[str, tuple[int, int]] = {
    "strategy_name": (1, 120), "summary": (1, 5000), "creator_info": (1, 2000),
    "methodology": (200, 10000), "risk_info": (100, 5000), "backtesting_info": (0, 10000),
    "disclaimer": (1, 2000)}
BILLING_PERIODS = ("one_time", "monthly", "quarterly", "annual")                   # R17.5
PERFORMANCE_SOURCES = ("creator_submitted", "saas_reported")                       # R18.1
MAX_DOCUMENTS = 10                                                                 # R17.7
DECISION_KINDS = ("submitted", "changes_requested", "resubmitted", "approved", "rejected",
                  "approval_revoked", "reopened", "published", "suspended", "restored",
                  "archived", "creator_reassigned")                                # R22.1 + amendment 1

# ---------------- reads ----------------
def get_listing(listing_id: int, org_id: int) -> dict | None                       # R24.6
def documents(listing_id: int, org_id: int) -> list[dict]                          # R17.7
def figures(listing_id: int, org_id: int) -> list[dict]                            # R18
def decisions(listing_id: int, org_id: int) -> list[dict]                          # R22.5
def approved_decision(listing_id: int, org_id: int) -> dict | None                 # R22.6, R24.1
def resubmission_count(listing_id: int, org_id: int) -> int                         # R19.5, R19.6
def publication_state(listing: dict) -> str                                        # R19.7, R26.9, R27.2
def review_queue(org_id: int, *, limit: int = 50, offset: int = 0) -> list[dict]   # R23.1, R23.2
def pending_count(org_id: int) -> int                                              # R23.7
def my_listings(org_id: int, creator_id: int) -> list[dict]                        # R23.8
def second_reviewer_available(org_id: int, creator_id: int) -> bool                # R21.3

# ---------------- writes ----------------
def create_listing(*, org_id: int, creator: dict, **fields) -> dict                # R17.1, R17.9
def validate_fields(payload: dict) -> dict                                         # R17.4, R17.6
def set_reviewable_fields(listing_id: int, user: dict, payload: dict) -> dict      # R20.3-R20.5
def add_document(listing_id: int, user: dict, upload: UploadFile) -> dict          # R17.7, R17.8
def remove_document(listing_id: int, user: dict, document_id: int) -> dict
def add_figure(listing_id: int, user: dict, **figure) -> dict                      # R18.5-R18.7
def remove_figure(listing_id: int, user: dict, figure_id: int) -> dict
def run_compliance(listing_id: int, org_id: int) -> dict                           # R25.1, R25.3, R25.5
def perform(listing_id: int, action: str, user: dict, *, note: str = "", ...) -> dict  # §7
def reassign_creator(listing_id: int, platform_owner: dict, new_creator_id: int) -> dict  # R21.7

# ---------------- the publication seam (R26) ----------------
MARKETPLACE_TARGET = os.getenv("MARKETPLACE_TARGET", "vyomquant_saas")
#: Every configuration variable the push needs, named so a refusal can name them (R26.2, R26.13).
PUBLICATION_ENV: tuple[str, ...] = ("MARKETPLACE_API_BASE_URL", "MARKETPLACE_API_TOKEN")
#: target -> callable(payload: dict) -> {"external_listing_id": str}. Empty, and a test asserts
#: it stays empty, exactly as publishing.CONNECTORS is (R26.1).
PUBLICATION_INTERFACE: dict[str, object] = {}

def publication_payload(listing_id: int, org_id: int) -> dict                      # R26.7, R18.8
def _dispatch_publication(payload: dict) -> dict                                   # R26.2, R26.6
@jobs.handler("listing_publish")
def publish_job(job: dict) -> dict                                                 # R26.4-R26.10
@jobs.handler("listing_withdraw")
def withdraw_job(job: dict) -> dict                                                # R27.1-R27.3
```

**`publication_state` is derived from rows, never stored** (R19.7, A13), in the shape of
`publishing.rollup`:

```python
def publication_state(listing: dict) -> str:
    """One of not_attempted, in_flight, confirmed, withdrawal_unconfirmed, attempts_exhausted.

    Read from listing_publications plus the jobs row that owns the current attempt chain:

      confirmed               a publish attempt with outcome 'confirmed' and no later
                              suspension
      withdrawal_unconfirmed  the status is suspended and the newest withdraw attempt is not
                              'confirmed'                                        (R27.2)
      in_flight               a jobs row with this listing's idempotency key in
                              ('queued', 'running')
      attempts_exhausted      that jobs row is 'failed'                          (R26.9)
      not_attempted           no publication record and no job
    """
```

**The publication job**, and the one subtlety in it:

```python
@jobs.handler("listing_publish")
def publish_job(job: dict) -> dict:
    """Push one approved Listing, or refuse and say exactly what is missing.

    Preconditions re-checked here rather than trusted from the enqueue, because the enqueue was
    minutes or hours ago:
      * status is still `approved`                                   -> else fail (R24.2)
      * fingerprint(reviewable_content(...)) equals the approved decision's  (R24.1)

    The distinction that matters for the queue: a *refusal* is recorded and the job completes;
    a *failure* raises and the queue retries. The two preconditions fall on opposite sides of
    that line, and the requirements put them there rather than taste:

      refusal   -- the fingerprint moved since approval (R22.6, R24.1). No retry can make it
                   true: a fresh review records a new approval with a new fingerprint, which
                   produces a new idempotency key and therefore a new job. A
                   listing_publications row with outcome 'refused' is written, the reviewer is
                   notified, and the handler returns a dict so the job is done.
      failure   -- the Listing_Status is no longer `approved` (R24.2 says "fail that job", and
                   unlike the fingerprint case the condition can become true again inside the
                   backoff window, because a reviewer can restore a suspended Listing or
                   re-approve a withdrawn one); or no implementation is registered, or a
                   configuration variable is absent, or the transport failed. The handler raises
                   with a message naming the Marketplace_Target write API, every name in
                   PUBLICATION_ENV and the Listing identifier, so jobs.fail retries with the
                   existing backoff up to max_attempts (R26.2, R26.8, R26.13).

    R26.9's notification on exhaustion is sent from inside the handler on its final attempt:
    `jobs.claim` increments `attempts` before the handler runs, so `job["attempts"] >=
    job["max_attempts"]` identifies the last one. The hole, stated because it is real: if the
    worker process dies, `jobs.reap` marks the row failed without the handler running, so the
    notification is missed. The derived `attempts_exhausted` state reads the jobs row, not the
    notification, so the dashboard stays truthful and the notification is best-effort.
    """
```

`_dispatch_publication` is `publishing._dispatch_publish`'s twin: it looks the target up in the
registry, and when the key is absent it raises a message naming what a person has to do. It uses
`urllib.request` with an explicit `https://` scheme assertion (R26.6) — `integrations.py` already
establishes `urllib` as this repository's outbound HTTP, so no package is added (R29.6).
Credentials are read from the environment at call time, never from a row, never logged, never
rendered; `MARKETPLACE_API_TOKEN` joins `safe.FIRST_PARTY_SECRET_ENVS` so the redacting log filter
already covers it (R26.12, R28.10).

**`saas_reported` has no writer on day one.** R18.3 restricts that provenance value to data from
`POST /events` or `SAAS_READONLY_DSN`, and no SaaS strategy feed exists. So the value is in the
CHECK constraint and in `PERFORMANCE_SOURCES`, the column and the required `source_at` are in the
schema, and nothing writes it. That is the same honesty as the empty interface registry: the shape
is ready and the absence is visible, rather than a creator-submitted figure being relabelled as
reported by the SaaS.

### 10. Routes

Every route is a plain `def` (see Architecture), guarded by `auth.require_role`, and renders through
`ui.admin_page` inside the existing layout (R30.1, R30.6). Every non-GET inherits the same-origin
check from `require_role` (R14.8, R24.8), and the unauthenticated behaviours in R14.5, R14.6, R24.4
and R24.5 are exactly what `require_role` already does — 303 to `/login?next=…` for a GET, 401
otherwise — so they need no new code and are covered by asserting the dependency is present.

| Route | Method | Min role | Requirement |
| --- | --- | --- | --- |
| `/admin/chat` | GET | viewer | R1.9, R1.10, R11.4 |
| `/admin/chat/new`, `/admin/chat` | GET, POST | editor | R1.1-R1.4, A8 |
| `/admin/chat/{id}` | GET | viewer | R5.6-R5.8, R9, R11.5 |
| `/admin/chat/{id}/updates` | GET | viewer | R10.2, R10.3, R10.7, R10.8 |
| `/admin/chat/{id}/messages` | POST | viewer | R5.1-R5.4, R8.1-R8.5, R9.1, R15 |
| `/admin/chat/{id}/messages/{mid}/edit`, `/delete`, `/moderate`, `/react`, `/pin` | POST | viewer | R6, R7, R9.6-R9.13 |
| `/admin/chat/{id}/attachment/{aid}` | GET | viewer | R8.10-R8.12 |
| `/admin/chat/{id}/thread/{mid}` | GET | viewer | R9.3, R9.4 |
| `/admin/chat/{id}/members`, `/members/{uid}/remove`, `/leave`, `/role` | POST | viewer | R2, R3.5-R3.6, R3.17 |
| `/admin/chat/{id}/settings`, `/status`, `/transfer` | POST | viewer | R1.7, R3.10, R16.1-R16.3 |
| `/admin/chat/search` | GET | viewer | R13 |
| `/admin/chat/oversight`, `/oversight/{id}`, `/oversight/{id}/owner`, `/restore` | GET, POST | owner | R4 |
| `/admin/marketplace` | GET | viewer | R23.8, R19.8 |
| `/admin/marketplace/new`, `/admin/marketplace` | GET, POST | editor | R17.1, R21.6 |
| `/admin/marketplace/{id}` | GET | viewer | R17.10, R19.8, R22.5 |
| `/admin/marketplace/{id}/fields`, `/documents`, `/figures` | POST | editor | R17, R18, R20.3-R20.5 |
| `/admin/marketplace/{id}/action` | POST | viewer | R20, R21, R27 — the single action handler, which calls `perform` and lets `check_action` decide |
| `/admin/marketplace/{id}/document/{did}` | GET | viewer | R17.11 |
| `/admin/marketplace/review` | GET | admin | R23.1, R23.5-R23.7 |
| `/admin/marketplace/review/{id}` | GET | admin | R23.3, R23.4, R22.8 |
| `/admin/marketplace/review/bulk` | POST | admin | R28.8 |

One action handler rather than one route per verb, because R20.13 and R20.14 require every status
question to be answered from the declared table: a route per verb is a second place for the answer
to live, and the first time the two disagree the button is the one that wins.

### 11. The four existing files this feature edits, and why each edit is unavoidable

| File | Edit | Why it cannot be avoided |
| --- | --- | --- |
| `main.py` | `app.include_router(chat.router)`, `app.include_router(marketplace.router)` | a router that is not included serves nothing |
| `jobs.py` | `_HANDLER_MODULES += ("chat", "marketplace")` | R29.7: handlers are registered by import, and that tuple is the only place the import happens |
| `nav.py` | three `FIRST_PARTY` entries and a generalised badge | R30.6 renders every page in the existing role-gated navigation; R11.4 and R23.7 each require a count on a nav entry, and `nav.BADGE_KEY` holds exactly one key today |
| `safe.py` | `MARKETPLACE_API_TOKEN` in `FIRST_PARTY_SECRET_ENVS` | R26.12 and R28.10 exclude credential values from logs, and that tuple is what the redacting filter reads |
| `.env.example` | thirteen variables above the generated connector marker at line 101 | R29.12 |

The nav entries take fresh `order_hint` values at the end of their groups, so no existing entry
moves relative to another:

```python
PageEntry("chat", "/admin/chat", "Chat", "viewer", "Growth", 30),
PageEntry("marketplace", "/admin/marketplace", "Strategy marketplace", "viewer", "Revenue", 40),
PageEntry("marketplace_review", "/admin/marketplace/review", "Marketplace review", "admin",
          "Revenue", 50),
```

`tests/test_prop_nav_regression.py` asserts that every legacy entry survives with its label and
that the per-role count never falls below the legacy count; adding entries satisfies both, so that
file needs no change.

The badge generalisation keeps `build_nav`'s signature and its existing contract for `pending`:

```python
#: key -> a counter that never raises, like nav.pending_drafts. A badge is rendered only when the
#: entry is visible to the role and the count is above zero.
BADGES: dict[str, Callable[[], int | None]] = {
    "approvals": pending_drafts,            # unchanged
    "chat": chat_unread_total,              # R11.4, R11.9
    "marketplace_review": pending_listings, # R23.7
}
```

Both new counters return `None` immediately when `auth.current_user()` is `None`, which is both
correct (a per-user unread badge is meaningless without a user, and the pending count is
organisation-scoped) and the reason the existing sidebar property tests keep running without a
database.

---

## Data Models

Two files: `growth_api/app/sql/016_chat.sql` and `growth_api/app/sql/017_marketplace.sql`
(R29.1; the split is argued in Architecture). Fifteen new tables — ten for chat, five for the
marketplace — two new columns on `organisations`, and no change to any pre-existing table
(R29.13).

### The idempotency strategy, per class of statement

`migrate.run()` executes **every** file in full on every startup, inside one transaction, under
advisory lock 727274. So "idempotent" here is stronger than "does not error": a statement must
also be *cheap* the second time, because its second run happens on every deploy and every
restart, in the critical path of the process coming up.

| Statement class | Idiom | Second-run cost | Why not the alternative |
| --- | --- | --- | --- |
| New table, with every CHECK, UNIQUE and FOREIGN KEY **declared inline** | `CREATE TABLE IF NOT EXISTS` | nothing: the whole statement is skipped | The repository's `ALTER TABLE … DROP CONSTRAINT IF EXISTS` / `ADD CONSTRAINT` pair (002, 005, 006, 011) is the right idiom for a constraint on a table that already exists, and the wrong one here: `ADD CONSTRAINT` re-validates every existing row, so a `CHECK (char_length(body) <= 4000)` written that way would scan the whole of `chat_messages` on every boot. Inline-at-creation is validated once, when the table is empty. |
| New column on an existing table (`organisations`) | `ADD COLUMN IF NOT EXISTS`, then `ALTER COLUMN … SET DEFAULT`, then `UPDATE … WHERE col IS NULL`, then `SET NOT NULL` | four no-op statements over a one-row table | This is 015's idiom verbatim, and it is kept so a reader recognises it. The `UPDATE` is guarded on the column being NULL, so it rewrites no row on a second run. |
| CHECK on an existing table (`organisations_chat_retention_range`) | `DROP CONSTRAINT IF EXISTS` then `ADD CONSTRAINT` | one validation scan of `organisations`, which holds one row per deployment | The established idiom, affordable precisely because the table it is applied to is tiny. |
| Index, unique index, partial index, expression index | `CREATE [UNIQUE] INDEX IF NOT EXISTS` | catalogue lookup | — |
| Extension | `CREATE EXTENSION IF NOT EXISTS pg_trgm` | catalogue lookup | A contrib extension shipped with the `postgres:16` image, not a Python package, so R29.6 is untouched. |
| An index that needs the extension | `DO $$ … IF EXISTS (SELECT 1 FROM pg_extension …) … END $$` | catalogue lookup | `CREATE INDEX … USING gin (body gin_trgm_ops)` raises when the extension is absent, and an exception here aborts the whole migration transaction and therefore the whole startup. A cluster whose Growth OS role cannot create extensions must still boot, with a slower search (R13.4's figure unreachable) rather than no application at all. This is the one new idiom in these files, and it exists for that failure mode alone. |

No statement in either file inserts, updates or deletes application data. The only `UPDATE`s are
the NULL backfills on `organisations`, which is what makes a re-apply unable to change a row a
user wrote.

### 016_chat.sql

```sql
-- v16: organisational group chat. Ten tables here, five more in 017, all
-- organisation-scoped (R29.4), all additive (R29.1), every statement a no-op on re-application
-- (R29.2) because migrate.py runs this file on every startup.

-- ----------------------------------------------------------------------------------------
-- organisations: the two chat policy values (R3.12, R16.5, A7, A10)
-- ----------------------------------------------------------------------------------------
-- Policy, not deployment configuration, so it lives on the organisation where a change has an
-- actor and an audit row -- the judgement 015 already made for auto_publish_enabled. Both
-- default to the safe value: transfer off (A10), retention at the shorter end of the accepted
-- range rather than the longer.
ALTER TABLE organisations
  ADD COLUMN IF NOT EXISTS chat_ownership_transfer_enabled BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS chat_retention_days             INTEGER NOT NULL DEFAULT 365;

ALTER TABLE organisations ALTER COLUMN chat_ownership_transfer_enabled SET DEFAULT false;
ALTER TABLE organisations ALTER COLUMN chat_retention_days             SET DEFAULT 365;
UPDATE organisations SET chat_ownership_transfer_enabled = false
 WHERE chat_ownership_transfer_enabled IS NULL;
UPDATE organisations SET chat_retention_days = 365 WHERE chat_retention_days IS NULL;
ALTER TABLE organisations ALTER COLUMN chat_ownership_transfer_enabled SET NOT NULL;
ALTER TABLE organisations ALTER COLUMN chat_retention_days             SET NOT NULL;

-- R16.6 in SQL rather than in Python: the accepted range is a property of the column, so a
-- future settings screen, a migration or a psql session cannot write 7 days.
ALTER TABLE organisations DROP CONSTRAINT IF EXISTS organisations_chat_retention_range;
ALTER TABLE organisations ADD CONSTRAINT organisations_chat_retention_range
  CHECK (chat_retention_days BETWEEN 30 AND 3650);

-- ----------------------------------------------------------------------------------------
-- chat_groups (R1, R16)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_groups (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  name          TEXT NOT NULL,
  description   TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'archived', 'deleted')),          -- Group_Status
  -- The recorded Group_Owner. NOT NULL is half of R3.2: a group cannot exist holding zero
  -- owners, whatever happens to the membership rows.
  owner_user_id BIGINT NOT NULL REFERENCES users(id),
  created_by    BIGINT REFERENCES users(id),
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  archived_at   TIMESTAMPTZ,
  deleted_at    TIMESTAMPTZ,
  deleted_by    BIGINT REFERENCES users(id),
  -- Set by the Retention_Sweep when the Deletion_Grace_Period has elapsed and the content is
  -- gone (R16.4). Distinct from deleted_at, because "deleted and recoverable" and "deleted and
  -- purged" are different answers to a Platform_Owner asking to restore it.
  purged_at     TIMESTAMPTZ,
  CONSTRAINT chat_groups_name_len CHECK (char_length(btrim(name)) BETWEEN 1 AND 80),  -- R1.2
  CONSTRAINT chat_groups_desc_len CHECK (char_length(description) <= 500),             -- R1.5
  -- R16.3 as an invariant: a deleted group always carries its deletion timestamp, and a row
  -- carrying one is always deleted. The grace-period arithmetic in R4.5 reads deleted_at, so a
  -- status and a stamp that disagree would make a group either unrestorable or immortal.
  CONSTRAINT chat_groups_deleted_stamp CHECK ((status = 'deleted') = (deleted_at IS NOT NULL)),
  -- Not redundant with the primary key: it is the target of the composite foreign keys below,
  -- which is how every child row's org_id is held equal to its group's.
  CONSTRAINT uq_chat_groups_org_id UNIQUE (org_id, id)
);

-- R1.4 in SQL. The expression index is the rule: case-folded, whitespace-trimmed uniqueness
-- within the organisation, over active and archived groups only, so deleting a group frees its
-- name. A read-then-insert check in Python would pass twice under concurrency.
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_groups_name
  ON chat_groups (org_id, lower(btrim(name)))
  WHERE status IN ('active', 'archived');

CREATE INDEX IF NOT EXISTS idx_chat_groups_oversight ON chat_groups (org_id, status, id DESC);
CREATE INDEX IF NOT EXISTS idx_chat_groups_creator   ON chat_groups (created_by, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_groups_purge     ON chat_groups (deleted_at)
  WHERE status = 'deleted' AND purged_at IS NULL;

-- ----------------------------------------------------------------------------------------
-- chat_group_members (R2, R3)
-- ----------------------------------------------------------------------------------------
-- A membership interval, not a flag: `ended_at` is what R2.4 sets, R2.5 reads and A11 relies
-- on, and a second row for a re-added user (R2.6) is how the history of who was in the group
-- when stays answerable.
CREATE TABLE IF NOT EXISTS chat_group_members (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id   BIGINT NOT NULL,
  user_id    BIGINT NOT NULL REFERENCES users(id),
  group_role TEXT NOT NULL DEFAULT 'member'
             CHECK (group_role IN ('owner', 'administrator', 'member')),      -- R3.1
  -- added_by and added_at exist so R15.5's "100 memberships per hour per user" is one indexed
  -- count over this table rather than a counter somebody has to keep.
  added_by   BIGINT REFERENCES users(id),
  added_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  ended_at   TIMESTAMPTZ,
  ended_by   BIGINT REFERENCES users(id),
  CONSTRAINT chat_members_end_order CHECK (ended_at IS NULL OR ended_at >= added_at),
  -- One foreign key to the group, not two. The composite form implies the group exists *and*
  -- holds this row's organisation equal to its group's, so a second single-column
  -- `REFERENCES chat_groups(id)` would add a check to every insert and assert nothing new.
  -- Every child table below follows the same rule.
  CONSTRAINT chat_members_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);

-- One live membership per user per group. Makes "add a member twice" a database error rather
-- than two rows that disagree about a role.
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_members_live
  ON chat_group_members (group_id, user_id) WHERE ended_at IS NULL;

-- The other half of R3.2, and the reason the ownership rules cannot be got wrong quietly: at
-- most one live `owner` membership per group, enforced by the index rather than by the writer.
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_members_one_owner
  ON chat_group_members (group_id) WHERE group_role = 'owner' AND ended_at IS NULL;

-- Serves the group list (R1.9), the chat badge (R11.4) and the membership subquery in search
-- (R13.1): "the groups this user is live in" is a one-column range scan.
CREATE INDEX IF NOT EXISTS idx_chat_members_user
  ON chat_group_members (user_id, group_id) WHERE ended_at IS NULL;

-- Serves the member list (R2.10) and the live member count (R1.10, R2.7).
CREATE INDEX IF NOT EXISTS idx_chat_members_group
  ON chat_group_members (group_id, group_role) WHERE ended_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_chat_members_added_by
  ON chat_group_members (added_by, added_at DESC);                            -- R15.5

-- ----------------------------------------------------------------------------------------
-- chat_group_capabilities (R3.3, R3.5, R3.6, R3.17)
-- ----------------------------------------------------------------------------------------
-- A row per granted capability rather than a TEXT[] on the membership, for three reasons: the
-- CHECK closes the vocabulary at exactly four values (R3.3) where an array would need a
-- function to constrain its elements; the unique index makes "1 to 4 distinct values" (R3.5)
-- true by construction rather than by a Python set(); and the grant carries its own granter and
-- timestamp, which R3.5 requires and an array cannot hold.
CREATE TABLE IF NOT EXISTS chat_group_capabilities (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id   BIGINT NOT NULL,
  user_id    BIGINT NOT NULL REFERENCES users(id),
  capability TEXT NOT NULL CHECK (capability IN ('manage_members', 'manage_settings',
                                                 'moderate_messages', 'pin_messages')),
  granted_by BIGINT REFERENCES users(id),
  granted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT chat_caps_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_caps
  ON chat_group_capabilities (group_id, user_id, capability);
-- Serves capabilities_of(), which runs on every request that touches a group.
CREATE INDEX IF NOT EXISTS idx_chat_caps_member
  ON chat_group_capabilities (group_id, user_id);

-- ----------------------------------------------------------------------------------------
-- chat_messages (R5, R6, R7, R9, R10, R13, R16)
-- ----------------------------------------------------------------------------------------
-- The hot table. Four nullable timestamp pairs rather than one status column, because deleted,
-- removed and purged are three different facts with three different readerships (see
-- "Chat body masking" above), and a single status would have to be widened every time a fourth
-- appears.
CREATE TABLE IF NOT EXISTS chat_messages (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id       BIGINT NOT NULL,
  author_id      BIGINT NOT NULL REFERENCES users(id),
  body           TEXT NOT NULL DEFAULT '',
  reply_to_id    BIGINT,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),                          -- R5.1 db clock
  edited_at      TIMESTAMPTZ,
  edited_by      BIGINT REFERENCES users(id),
  deleted_at     TIMESTAMPTZ,
  deleted_by     BIGINT REFERENCES users(id),
  removed_at     TIMESTAMPTZ,
  removed_by     BIGINT REFERENCES users(id),
  removal_reason TEXT NOT NULL DEFAULT '',
  purged_at      TIMESTAMPTZ,
  CONSTRAINT chat_messages_body_len CHECK (char_length(body) <= 4000),        -- R5.3
  -- R7.2 in SQL: a moderation removal cannot exist without the reason the author is owed. The
  -- Python check produces the 400 with the message; this stops a removal row being written any
  -- other way.
  CONSTRAINT chat_messages_removal_reason
    CHECK (removed_at IS NULL OR char_length(btrim(removal_reason)) >= 10),
  -- The poll index, declared as a constraint because it is also a foreign key target. See the
  -- index notes below.
  CONSTRAINT uq_chat_messages_group_id UNIQUE (group_id, id),
  CONSTRAINT chat_messages_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE,
  -- R9.2 in SQL. A reply reference naming a message in another group -- or another
  -- organisation, which is the same thing once the previous constraint holds -- is not refused
  -- by a Python lookup that somebody can forget to write; it is unwritable. NULL reply_to_id
  -- skips the check under MATCH SIMPLE, which is what makes a non-reply legal.
  --
  -- No referential action, deliberately. Nothing in the application hard-deletes a message:
  -- R6.6 and R16.7 both retain the row. The only path that removes one is the cascade from a
  -- purged group, which removes the parent and the reply in the same statement, where a NO
  -- ACTION check is satisfied at statement end. ON DELETE SET NULL was considered and rejected:
  -- it would silently sever a reply from its parent, which is R9.5's placeholder case handled
  -- by losing the evidence instead of rendering it.
  CONSTRAINT chat_messages_reply_same_group
    FOREIGN KEY (group_id, reply_to_id) REFERENCES chat_messages (group_id, id)
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_author_recent
  ON chat_messages (author_id, created_at DESC);                              -- R15.1, R15.2, R15.6
CREATE INDEX IF NOT EXISTS idx_chat_messages_retention
  ON chat_messages (org_id, created_at) WHERE purged_at IS NULL;              -- R16.7
CREATE INDEX IF NOT EXISTS idx_chat_messages_reply
  ON chat_messages (reply_to_id) WHERE reply_to_id IS NOT NULL;               -- R9.3, R9.4

-- ----------------------------------------------------------------------------------------
-- chat_message_revisions (R6.3, R16.7)
-- ----------------------------------------------------------------------------------------
-- A message child rather than a group child, so its foreign key is the plain single-column one:
-- pairing its org_id with the message's would need a second unique index on (org_id, id) over
-- the largest table in the schema, and the message's own organisation is already held equal to
-- its group's by the constraint above. `chat_reactions` is the same case.
CREATE TABLE IF NOT EXISTS chat_message_revisions (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  message_id    BIGINT NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
  previous_body TEXT NOT NULL,
  edited_by     BIGINT REFERENCES users(id),
  edited_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  purged_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_chat_revisions_message
  ON chat_message_revisions (message_id, edited_at);

-- ----------------------------------------------------------------------------------------
-- chat_attachments (R8)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_attachments (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id    BIGINT NOT NULL,
  message_id  BIGINT NOT NULL,
  -- 1..5, which is R8.5 in SQL: with the unique index below, a sixth attachment has no legal
  -- seq to take. The ordinal is also the render order, which the poll fragment needs.
  seq         SMALLINT NOT NULL,
  uploader_id BIGINT NOT NULL REFERENCES users(id),
  filename    TEXT NOT NULL,               -- storage.safe_filename output, display only
  mime        TEXT NOT NULL,               -- from storage.check_type, never from the request
  bytes       BIGINT NOT NULL,
  sha256      TEXT NOT NULL,
  storage_key TEXT NOT NULL,               -- storage.build_key output (R14.10)
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  purged_at   TIMESTAMPTZ,
  CONSTRAINT chat_attachments_seq_cap CHECK (seq BETWEEN 1 AND 5),            -- R8.5
  CONSTRAINT chat_attachments_bytes   CHECK (bytes >= 0),
  CONSTRAINT chat_attachments_sha     CHECK (sha256 ~ '^[0-9a-f]{64}$'),      -- R8.6
  CONSTRAINT chat_attachments_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE,
  -- The attachment's group equals its message's group, so R8.10's request-time membership
  -- check can trust `group_id` on this row rather than joining back through the message.
  CONSTRAINT chat_attachments_message FOREIGN KEY (group_id, message_id)
    REFERENCES chat_messages (group_id, id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_attachments_seq
  ON chat_attachments (message_id, seq);
CREATE INDEX IF NOT EXISTS idx_chat_attachments_uploader
  ON chat_attachments (uploader_id, created_at DESC);                         -- R15.3
CREATE INDEX IF NOT EXISTS idx_chat_attachments_purge
  ON chat_attachments (org_id, created_at) WHERE purged_at IS NULL;           -- R16.7

-- ----------------------------------------------------------------------------------------
-- chat_reactions (R9.6-R9.10)
-- ----------------------------------------------------------------------------------------
-- The primary key *is* R9.7: at most one reaction per key per user per message. The toggle of
-- R9.8 is then a DELETE-or-INSERT against a key that cannot be duplicated, so two simultaneous
-- taps cannot leave two rows.
CREATE TABLE IF NOT EXISTS chat_reactions (
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  message_id   BIGINT NOT NULL REFERENCES chat_messages(id) ON DELETE CASCADE,
  user_id      BIGINT NOT NULL REFERENCES users(id),
  reaction_key TEXT NOT NULL CHECK (reaction_key IN ('up', 'down', 'heart', 'celebrate',
                                                     'eyes', 'question')),    -- R9.6
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (message_id, user_id, reaction_key)
);
CREATE INDEX IF NOT EXISTS idx_chat_reactions_message
  ON chat_reactions (message_id, reaction_key);                               -- R9.10

-- ----------------------------------------------------------------------------------------
-- chat_pins (R9.11-R9.13)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS chat_pins (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id   BIGINT NOT NULL,
  message_id BIGINT NOT NULL,
  pinned_by  BIGINT NOT NULL REFERENCES users(id),
  pinned_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT chat_pins_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE,
  -- R9.11 in SQL: a pin cannot name a message from another group.
  CONSTRAINT chat_pins_message FOREIGN KEY (group_id, message_id)
    REFERENCES chat_messages (group_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_pins ON chat_pins (group_id, message_id);
CREATE INDEX IF NOT EXISTS idx_chat_pins_group ON chat_pins (group_id, pinned_at DESC);

-- ----------------------------------------------------------------------------------------
-- chat_read_positions (R11, A4)
-- ----------------------------------------------------------------------------------------
-- One row per member per group, which is R11.1 as a primary key, and A4's whole argument: the
-- unread count and the per-message read receipts are both derived from this one set, so they
-- cannot disagree with each other.
CREATE TABLE IF NOT EXISTS chat_read_positions (
  org_id               BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id             BIGINT NOT NULL,
  user_id              BIGINT NOT NULL REFERENCES users(id),
  last_read_message_id BIGINT NOT NULL DEFAULT 0,
  updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (group_id, user_id),
  CONSTRAINT chat_read_positions_nonneg CHECK (last_read_message_id >= 0),
  CONSTRAINT chat_read_positions_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);
-- Serves the badge (R11.4): every position this user holds, in one range scan.
CREATE INDEX IF NOT EXISTS idx_chat_read_positions_user
  ON chat_read_positions (user_id, group_id);

-- ----------------------------------------------------------------------------------------
-- chat_oversight_reads (R4.2, R4.3)
-- ----------------------------------------------------------------------------------------
-- A projection of the `chat_oversight_read` audit rows, written in the same transaction as the
-- audit row by the single writer `record_oversight_read`.
--
-- Why both. R4.2 requires the audit row and R29.10 requires it to go through `auth.audit`, so
-- the audit row is not optional. R4.3 then requires a *member-facing* 90-day count per group,
-- and audit_log holds the group only inside a free-text `target`. Deriving a disclosure screen
-- by pattern-matching that string would make the audit message format load-bearing for a
-- member-visible number, and the first harmless edit to it would silently zero the count. The
-- cost of the projection is one extra row; the cost of not having it is a disclosure that
-- breaks without failing.
CREATE TABLE IF NOT EXISTS chat_oversight_reads (
  id       BIGSERIAL PRIMARY KEY,
  org_id   BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  group_id BIGINT NOT NULL,
  user_id  BIGINT NOT NULL REFERENCES users(id),
  at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT chat_oversight_group FOREIGN KEY (org_id, group_id)
    REFERENCES chat_groups (org_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_chat_oversight_group
  ON chat_oversight_reads (group_id, at DESC);

-- ----------------------------------------------------------------------------------------
-- search support (R13.2, R13.4)
-- ----------------------------------------------------------------------------------------
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Guarded, not bare: see the idempotency table. A cluster where the extension cannot be created
-- must still start.
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
    CREATE INDEX IF NOT EXISTS gin_chat_messages_body_trgm
      ON chat_messages USING gin (body gin_trgm_ops);
    CREATE INDEX IF NOT EXISTS gin_chat_attachments_filename_trgm
      ON chat_attachments USING gin (filename gin_trgm_ops);
  END IF;
END $$;
```

### Every index in 016, and the query it serves

| Index | Query | Requirement |
| --- | --- | --- |
| `uq_chat_messages_group_id (group_id, id)` | **the poll**: `WHERE group_id = %s AND org_id = %s AND m.id > %s ORDER BY m.id LIMIT 200`, and the group-view page in the other direction (`id < %s ORDER BY id DESC`), and the per-group unread count (`id > position`) | R10.3, R10.8, R5.7, R5.8, R11.3 |
| `uq_chat_groups_name (org_id, lower(btrim(name))) WHERE status IN (…)` | the duplicate-name refusal, as a constraint rather than a lookup | R1.4 |
| `idx_chat_groups_oversight (org_id, status, id DESC)` | the platform owner's all-groups list | R4.1 |
| `idx_chat_groups_creator (created_by, created_at DESC)` | groups created by this user in the last 86,400 s | R15.4 |
| `idx_chat_groups_purge (deleted_at) WHERE status='deleted' AND purged_at IS NULL` | the sweep's "deleted longer ago than the grace period" scan | R16.4 |
| `uq_chat_members_live (group_id, user_id) WHERE ended_at IS NULL` | `membership()`'s LEFT JOIN probe, on every authorised request | R3.14, R14.3 |
| `uq_chat_members_one_owner (group_id) WHERE group_role='owner' AND ended_at IS NULL` | nothing reads it; it exists to refuse a second owner | R3.2 |
| `idx_chat_members_user (user_id, group_id) WHERE ended_at IS NULL` | the group list, the badge sum, and search's membership subquery | R1.9, R11.4, R13.1 |
| `idx_chat_members_group (group_id, group_role) WHERE ended_at IS NULL` | the member list and the live member count | R2.10, R1.10, R2.7 |
| `idx_chat_members_added_by (added_by, added_at DESC)` | memberships added by this user in the last 3,600 s | R15.5 |
| `idx_chat_caps_member (group_id, user_id)` | `capabilities_of`, on every request | R3.14 |
| `idx_chat_messages_author_recent (author_id, created_at DESC)` | the per-group and per-org message rate counts, and the duplicate-body check reads this user's newest row in the group from the same index | R15.1, R15.2, R15.6 |
| `idx_chat_messages_retention (org_id, created_at) WHERE purged_at IS NULL` | the sweep's horizon scan, which skips already-purged rows, so a second run over an unchanged horizon reads almost nothing | R16.7, R16.8 |
| `idx_chat_messages_reply (reply_to_id) WHERE reply_to_id IS NOT NULL` | the recursive thread walk and the per-root thread count | R9.3, R9.4 |
| `uq_chat_attachments_seq (message_id, seq)` | the attachment subquery in every message read, and the 5-attachment refusal | R8.1, R8.5 |
| `idx_chat_attachments_uploader (uploader_id, created_at DESC)` | attachments uploaded in the last 600 s | R15.3 |
| `idx_chat_reactions_message (message_id, reaction_key)` | the grouped reaction counts in every message read | R9.10 |
| `idx_chat_pins_group (group_id, pinned_at DESC)` | the pinned block above the history, and the 20-pin count | R9.11, R9.12 |
| `idx_chat_read_positions_user (user_id, group_id)` | the badge, and the unread count per group in the group list | R11.4, R11.3 |
| `idx_chat_oversight_group (group_id, at DESC)` | the 90-day oversight count and the most recent read | R4.3 |
| `gin_chat_messages_body_trgm`, `gin_chat_attachments_filename_trgm` | `ILIKE '%needle%'` over body and filename, which no btree can serve | R13.2, R13.4 |

Two deliberate omissions, because an index that nothing needs is a write cost on the hottest
table in the schema:

- **No `(group_id, id) INCLUDE (author_id)`.** The unread count would then be index-only, but
  it would duplicate the key columns of `uq_chat_messages_group_id` and add a second index to
  maintain on every insert. The count is bounded by the member's unread backlog, not by the
  group's history, so the heap probes are paid only by somebody who has been away. If the group
  list shows up in R10.4's p95, adding the `INCLUDE` is the first move, and it is a one-line
  migration.
- **No full-text (`tsvector`) index.** R13.2 requires a case-insensitive substring match over
  bodies *and* file names; `to_tsvector` matches lexemes, so `tsquery` would not find `quant` in
  `vyomquant` and R13.2 would be quietly unmet. Trigram matching is the honest index for the
  stated rule, with the two-character limitation recorded in Components §5.

### What 016 makes a database rule rather than a Python rule, and what it cannot

| Rule | Mechanism | Requirement |
| --- | --- | --- |
| Group status is one of three values; group role one of three; capability one of four; reaction key one of six | inline `CHECK` | R16.1-R16.3, R3.1, R3.3, R9.6 |
| A deleted group always carries a deletion timestamp | inline `CHECK` biconditional | R16.3, R4.5 |
| Group name 1-80 after trimming; description ≤ 500; body ≤ 4,000 | inline `CHECK` | R1.2, R1.5, R5.3 |
| A moderation removal always carries a ≥ 10-character reason | inline `CHECK` | R7.2 |
| Case-folded group name uniqueness among live groups | unique expression index | R1.4 |
| At most one live owner per group | unique partial index | R3.2 |
| At most one live membership per user per group | unique partial index | R2.3 |
| A capability subset holds distinct values | unique index | R3.5 |
| At most one reaction per key per user per message | primary key | R9.7 |
| At most one read position per member per group | primary key | R11.1 |
| At most five attachments per message | `CHECK seq BETWEEN 1 AND 5` plus unique `(message_id, seq)` | R8.5 |
| A reply reference names a message in the same group | composite self foreign key | R9.2 |
| Every child row's organisation equals its group's organisation | composite foreign keys to `chat_groups (org_id, id)` | R14.4, R29.4 |
| Retention days within 30-3,650 | `CHECK` on `organisations` | R16.6 |

Four rules stay in Python, and it is worth being explicit about why rather than leaving a reader
to assume they were forgotten:

- **"Exactly one owner", the lower half.** The index gives *at most* one live owner;
  `chat_groups.owner_user_id NOT NULL` gives *at least* one recorded owner. Nothing in
  PostgreSQL can assert "the group has a live membership row whose role is owner" without a
  trigger or a deferred constraint, and a trigger would put an authorisation rule somewhere no
  reader of `chat.py` would look for it. `set_owner` is the single writer of both sides inside
  one transaction, and Property 1 below is the assertion that no operation sequence breaks the
  pairing.
- **The 200-member cap and the 20-pin cap.** A count cap is not expressible as a row constraint.
  Both are checked inside the transaction that takes `SELECT … FOR UPDATE` on the group row
  (the same lock the poll cursor needs for id ordering), so two concurrent adds cannot both see
  199. Property 12 asserts the invariant over generated sequences.
- **The six rate limits.** Window counts over rows, not row constraints.
- **The three-way body masking.** Expressible as SQL (`BODY_SQL`), but it is a read-time
  projection rather than a constraint, since the rows must survive the masking (R7.7, R16.7).

### 017_marketplace.sql

```sql
-- v17: strategy marketplace submission and approval. Five tables, no column on organisations:
-- unlike chat (A10) the marketplace has no policy switch, because A14 removes the only one that
-- would have existed -- self-approval is refused for every role, so there is nothing to toggle.

-- ----------------------------------------------------------------------------------------
-- strategy_listings (R17, R19, R20)
-- ----------------------------------------------------------------------------------------
-- The ten Reviewable_Field_Set values live here as columns, not as a JSONB blob, for the reason
-- 015 gives for per-platform metadata: a validator that reaches into a blob by key passes
-- silently when the key is misspelled, and these ten values are the input to a SHA-256 that an
-- approval is recorded against. Three of the ten are child tables, because they are sets:
-- supporting documents, performance figures and backtesting figures.
CREATE TABLE IF NOT EXISTS strategy_listings (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  -- Exactly one Listing_Creator (R17.2), reassignable only by a Platform_Owner (R21.7).
  creator_user_id    BIGINT NOT NULL REFERENCES users(id),
  status             TEXT NOT NULL DEFAULT 'draft'
                     CHECK (status IN ('draft', 'pending_review', 'changes_requested',
                                       'approved', 'rejected', 'published', 'suspended',
                                       'archived')),                          -- R19.1, A13
  strategy_name      TEXT NOT NULL DEFAULT '',
  summary            TEXT NOT NULL DEFAULT '',
  creator_info       TEXT NOT NULL DEFAULT '',
  methodology        TEXT NOT NULL DEFAULT '',
  risk_info          TEXT NOT NULL DEFAULT '',
  backtesting_info   TEXT NOT NULL DEFAULT '',
  disclaimer         TEXT NOT NULL DEFAULT '',
  -- Pricing as three columns (R17.5). Minor units in a BIGINT, never a float: this is the
  -- judgement 005_money_multicurrency.sql already made for every other amount in the schema.
  price_amount_minor BIGINT NOT NULL DEFAULT 0,
  price_currency     TEXT NOT NULL DEFAULT 'INR',
  billing_period     TEXT NOT NULL DEFAULT 'one_time'
                     CHECK (billing_period IN ('one_time', 'monthly', 'quarterly', 'annual')),
  -- The Compliance_Gate result of the most recent run, plus the fingerprint it ran against
  -- (R25.5, R25.8). The fingerprint inside the JSON is what turns "the gate has seen this text"
  -- from a promise into a comparison.
  compliance         JSONB,
  -- The Marketplace_Target's identifier for the listing, written only by `confirm_published`
  -- from a confirmation payload (R26.5). Retained through suspension because the withdrawal
  -- call needs it.
  external_listing_id TEXT,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT uq_strategy_listings_org_id UNIQUE (org_id, id),
  -- R17.4 in SQL, with one asymmetry that is a decision rather than an oversight: upper bounds
  -- are unconditional, lower bounds apply only once the field is non-empty. A draft has to be
  -- saveable before it is complete (R20.3), so `methodology` must accept '' while refusing 199
  -- characters; the presence of each Required_Field is checked at submission by `check_action`
  -- (R20.1, R20.2), which is the moment the requirement actually attaches.
  CONSTRAINT listings_name_len        CHECK (char_length(strategy_name) <= 120),
  CONSTRAINT listings_summary_len     CHECK (char_length(summary) <= 5000),
  CONSTRAINT listings_creator_len     CHECK (char_length(creator_info) <= 2000),
  CONSTRAINT listings_methodology_len CHECK (char_length(methodology) = 0
                                             OR char_length(methodology) BETWEEN 200 AND 10000),
  CONSTRAINT listings_risk_len        CHECK (char_length(risk_info) = 0
                                             OR char_length(risk_info) BETWEEN 100 AND 5000),
  CONSTRAINT listings_backtest_len    CHECK (char_length(backtesting_info) <= 10000),
  CONSTRAINT listings_disclaimer_len  CHECK (char_length(disclaimer) <= 2000),
  CONSTRAINT listings_price_nonneg    CHECK (price_amount_minor >= 0),
  CONSTRAINT listings_currency_iso    CHECK (price_currency ~ '^[A-Z]{3}$'),  -- R17.5
  -- R26.5 as an invariant: no row can sit in `published` without the external identifier a
  -- confirmation carried. This is the one place the public-visibility rule is expressible as a
  -- row constraint, so it is taken.
  --
  -- One-directional on purpose. The biconditional was written first and rejected: a suspended
  -- listing keeps the identifier it was published under, because the withdrawal job needs it to
  -- name the row it is withdrawing, and `(status='published') = (external_listing_id IS NOT
  -- NULL)` would force that identifier to be erased at exactly the moment it is needed.
  CONSTRAINT listings_published_needs_external
    CHECK (status <> 'published' OR external_listing_id IS NOT NULL)
);

-- The review queue (R23.1) and its navigation count (R23.7). Partial, so the index holds only
-- the listings waiting on somebody: at 10,000 listings with 20 pending, the queue scan reads 20
-- index entries, which is what makes R23.6's figure a property of the shape rather than a hope.
CREATE INDEX IF NOT EXISTS idx_listings_queue
  ON strategy_listings (org_id, id) WHERE status = 'pending_review';
CREATE INDEX IF NOT EXISTS idx_listings_creator
  ON strategy_listings (org_id, creator_user_id, updated_at DESC);            -- R23.8
CREATE INDEX IF NOT EXISTS idx_listings_status
  ON strategy_listings (org_id, status, updated_at DESC);                     -- R19.8

-- ----------------------------------------------------------------------------------------
-- listing_documents (R17.7, R17.8, R17.11)
-- ----------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS listing_documents (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  listing_id  BIGINT NOT NULL,
  seq         SMALLINT NOT NULL,                                             -- 1..10, R17.8
  uploaded_by BIGINT NOT NULL REFERENCES users(id),
  filename    TEXT NOT NULL,
  mime        TEXT NOT NULL,
  bytes       BIGINT NOT NULL,
  sha256      TEXT NOT NULL,
  storage_key TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT listing_documents_seq_cap CHECK (seq BETWEEN 1 AND 10),
  CONSTRAINT listing_documents_sha     CHECK (sha256 ~ '^[0-9a-f]{64}$'),
  -- Composite, for the reason 016 gives: the listing's existence and this row's organisation in
  -- one constraint. Every child table in this file follows it.
  CONSTRAINT listing_documents_listing FOREIGN KEY (org_id, listing_id)
    REFERENCES strategy_listings (org_id, id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_listing_documents_seq
  ON listing_documents (listing_id, seq);

-- ----------------------------------------------------------------------------------------
-- listing_figures (R18)
-- ----------------------------------------------------------------------------------------
-- Every performance and backtesting number, each carrying its own provenance. A4 of the money
-- work applies here too: the value is stored as submitted text rather than as a numeric,
-- because R18.2 requires it stored exactly as submitted and R18.4 forbids Growth OS performing
-- any arithmetic over it. A numeric column invites exactly the aggregation the requirement
-- prohibits; text makes "carried, never computed" (A15) structural.
CREATE TABLE IF NOT EXISTS listing_figures (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  listing_id   BIGINT NOT NULL,
  kind         TEXT NOT NULL CHECK (kind IN ('performance', 'backtest')),
  source       TEXT NOT NULL CHECK (source IN ('creator_submitted', 'saas_reported')),  -- R18.1
  -- When the SaaS reported it (R18.3). Required for a saas_reported figure, meaningless for a
  -- creator_submitted one, which the CHECK says rather than a comment.
  source_at    TIMESTAMPTZ,
  period_start DATE NOT NULL,
  period_end   DATE NOT NULL,
  scope        TEXT NOT NULL,
  metric       TEXT NOT NULL,
  value_text   TEXT NOT NULL,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT listing_figures_period   CHECK (period_end >= period_start),     -- R18.7
  CONSTRAINT listing_figures_scope    CHECK (char_length(scope) BETWEEN 1 AND 200),  -- R18.5
  CONSTRAINT listing_figures_metric   CHECK (char_length(metric) BETWEEN 1 AND 120),
  CONSTRAINT listing_figures_reported CHECK (source <> 'saas_reported'
                                             OR source_at IS NOT NULL),      -- R18.3
  CONSTRAINT listing_figures_listing FOREIGN KEY (org_id, listing_id)
    REFERENCES strategy_listings (org_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_listing_figures_listing
  ON listing_figures (listing_id, kind, id);                                 -- R18.8, fingerprint

-- ----------------------------------------------------------------------------------------
-- listing_decisions (R22, R28.8)
-- ----------------------------------------------------------------------------------------
-- Append-only, in `social_approvals`' shape: nothing in the application updates or deletes a
-- row here, which is what makes R22.3 a property of the code rather than a policy.
--
-- `bulk_of` and the null-listing parent row are 015's bulk idiom, carried over unchanged
-- (R28.8): one person approving nine listings after reading them once writes one parent row
-- carrying the count and nine children pointing at it, so "was this reviewed individually" has
-- an answer.
CREATE TABLE IF NOT EXISTS listing_decisions (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  -- Nullable for the bulk parent row only; the CHECK below pairs it with the mode. A NULL here
  -- skips the composite foreign key under MATCH SIMPLE, which is exactly what a parent row
  -- belonging to no single listing needs.
  listing_id  BIGINT,
  kind        TEXT NOT NULL
              CHECK (kind IN ('submitted', 'changes_requested', 'resubmitted', 'approved',
                              'rejected', 'approval_revoked', 'reopened', 'published',
                              'suspended', 'restored', 'archived', 'creator_reassigned')),
  -- from_status and to_status make the chain replayable: the status history of a listing is
  -- reconstructible from these two columns alone, which is how Property 17 checks that the
  -- decision table and the status column never diverge. to_status is NULL for an action that
  -- changes no status (publish, creator_reassigned).
  from_status TEXT,
  to_status   TEXT,
  actor_id    BIGINT REFERENCES users(id),
  note        TEXT NOT NULL DEFAULT '',
  -- The Content_Fingerprint at the moment of the decision (R22.1). The value on the most recent
  -- `approved` row is what every later publication is compared against (R22.6, R24.1).
  fingerprint TEXT,
  mode        TEXT NOT NULL DEFAULT 'individual'
              CHECK (mode IN ('individual', 'bulk', 'system')),
  bulk_of     BIGINT REFERENCES listing_decisions(id) ON DELETE SET NULL,
  bulk_count  INTEGER,
  -- Carried on a `published` decision, so the record of the decision names the external row it
  -- created (R26.5).
  external_listing_id TEXT,
  at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT listing_decisions_bulk_parent
    CHECK ((listing_id IS NULL) = (mode = 'bulk' AND bulk_of IS NULL)),
  CONSTRAINT listing_decisions_fingerprint_hex
    CHECK (fingerprint IS NULL OR fingerprint ~ '^[0-9a-f]{64}$'),
  -- R26.5 again, from the history side: a `published` decision without an external identifier
  -- would be a record of something that did not happen.
  CONSTRAINT listing_decisions_published_external
    CHECK (kind <> 'published' OR external_listing_id IS NOT NULL),
  -- An `approved` decision without a fingerprint would make R22.6 unanswerable.
  CONSTRAINT listing_decisions_approved_fingerprint
    CHECK (kind <> 'approved' OR fingerprint IS NOT NULL),
  CONSTRAINT listing_decisions_listing FOREIGN KEY (org_id, listing_id)
    REFERENCES strategy_listings (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_listing_decisions_history
  ON listing_decisions (listing_id, at, id);                                 -- R22.5
-- Serves the queue's ordering (R23.1) and the derived resubmission count (R19.5): both read
-- only the submission kinds, so the index holds only those rows.
CREATE INDEX IF NOT EXISTS idx_listing_decisions_submission
  ON listing_decisions (listing_id, at DESC)
  WHERE kind IN ('submitted', 'resubmitted');
-- Serves `approved_decision`, which every publish and every publication job calls.
CREATE INDEX IF NOT EXISTS idx_listing_decisions_approved
  ON listing_decisions (listing_id, at DESC) WHERE kind = 'approved';
CREATE INDEX IF NOT EXISTS idx_listing_decisions_bulk
  ON listing_decisions (bulk_of) WHERE bulk_of IS NOT NULL;                  -- R28.8

-- ----------------------------------------------------------------------------------------
-- listing_publications (R26.10, R27.2, R27.3, R19.7)
-- ----------------------------------------------------------------------------------------
-- One row per Publication_Interface attempt, append-only. The Publication_State is derived from
-- this table plus the jobs row (A13, R19.7), and no column anywhere holds it.
CREATE TABLE IF NOT EXISTS listing_publications (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  listing_id  BIGINT NOT NULL,
  attempt_kind TEXT NOT NULL CHECK (attempt_kind IN ('publish', 'withdraw')),
  outcome     TEXT NOT NULL CHECK (outcome IN ('confirmed', 'refused', 'failed')),
  -- The fingerprint the attempt carried, so a confirmed publication records which content went
  -- out, not merely that something did (R26.7).
  fingerprint TEXT,
  decision_id BIGINT REFERENCES listing_decisions(id) ON DELETE SET NULL,
  job_id      BIGINT,
  external_listing_id TEXT,
  -- Never formatted from a credential value; see R26.12 and `jobs.fail`'s own note.
  failure_reason TEXT NOT NULL DEFAULT '',
  at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT listing_publications_confirmed_external
    CHECK (outcome <> 'confirmed' OR attempt_kind <> 'publish'
           OR external_listing_id IS NOT NULL),
  CONSTRAINT listing_publications_failed_reason
    CHECK (outcome = 'confirmed' OR char_length(failure_reason) > 0),
  CONSTRAINT listing_publications_listing FOREIGN KEY (org_id, listing_id)
    REFERENCES strategy_listings (org_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_listing_publications_listing
  ON listing_publications (listing_id, at DESC);                             -- R19.7, R27.2
-- One confirmed publication per external identifier: whatever a retry does, two listings cannot
-- both claim the same row in the Marketplace_Target. 015's uq_social_targets_external_post, for
-- the same reason.
CREATE UNIQUE INDEX IF NOT EXISTS uq_listing_publications_external
  ON listing_publications (external_listing_id)
  WHERE outcome = 'confirmed' AND attempt_kind = 'publish';
```

### Every index in 017, and the query it serves

| Index | Query | Requirement |
| --- | --- | --- |
| `idx_listings_queue (org_id, id) WHERE status='pending_review'` | the review queue, and the pending count on the nav entry | R23.1, R23.6, R23.7 |
| `idx_listings_creator (org_id, creator_user_id, updated_at DESC)` | the creator's own-listings screen | R23.8 |
| `idx_listings_status (org_id, status, updated_at DESC)` | the marketplace index page grouped by status | R19.8 |
| `uq_listing_documents_seq (listing_id, seq)` | the document list on both screens, and the 10-document refusal | R17.7, R17.8 |
| `idx_listing_figures_listing (listing_id, kind, id)` | the figure block on both screens, and the figure half of `reviewable_content` | R18.8, R22.2 |
| `idx_listing_decisions_history (listing_id, at, id)` | the full decision history, oldest first | R22.5 |
| `idx_listing_decisions_submission (listing_id, at DESC) WHERE kind IN (…)` | the queue's "oldest submission first" ordering, the age in hours, and the resubmission count | R23.1, R23.2, R19.5 |
| `idx_listing_decisions_approved (listing_id, at DESC) WHERE kind='approved'` | `approved_decision`, read by every publish action and every publication job | R22.6, R24.1 |
| `idx_listing_decisions_bulk (bulk_of)` | the children of one bulk decision | R28.8 |
| `idx_listing_publications_listing (listing_id, at DESC)` | `publication_state`, on every screen that shows a listing | R19.7, R27.2 |
| `uq_listing_publications_external` | nothing reads it; it refuses a second confirmation for one external row | R26.4, R26.5 |

### What 017 makes a database rule rather than a Python rule, and what it cannot

| Rule | Mechanism | Requirement |
| --- | --- | --- |
| Status is one of exactly eight values | inline `CHECK` | R19.1 |
| Billing period one of four; currency an ISO-4217-shaped code; price non-negative | inline `CHECK` | R17.5 |
| Field upper bounds always, lower bounds once non-empty | inline `CHECK` | R17.4, R20.3 |
| A measurement period never ends before it starts; scope 1-200 characters | inline `CHECK` | R18.5, R18.7 |
| A `saas_reported` figure carries a source timestamp | inline `CHECK` | R18.3 |
| A `published` listing carries an external listing identifier | inline `CHECK` | R26.5 |
| A `published` decision carries an external identifier; an `approved` decision carries a fingerprint | inline `CHECK` | R22.1, R26.5 |
| A fingerprint is 64 lower-case hex characters | inline `CHECK` | R22.2 |
| A bulk parent row is the only row without a listing | inline `CHECK` | R28.8 |
| At most ten documents per listing | `CHECK seq BETWEEN 1 AND 10` plus unique `(listing_id, seq)` | R17.8 |
| One confirmed publication per external identifier | unique partial index | R26.4 |
| Every child row's organisation equals its listing's | composite foreign keys to `strategy_listings (org_id, id)` | R24.6, R29.4 |

Staying in Python, deliberately:

- **The transition table itself.** A `CHECK` cannot see the previous value of a row, so
  "`approved` is reachable only from `pending_review`" is `ACTIONS` plus the claiming
  `UPDATE … WHERE status = %s`. The database contributes the concurrency half (R20.15); the
  table contributes the legality half (R20.14).
- **Append-only-ness of `listing_decisions`.** `REVOKE UPDATE, DELETE` would be the real
  enforcement, and it does nothing here: `growth-api` connects as the cluster superuser, which
  bypasses table privileges exactly as it bypasses RLS (NG3). Writing a `REVOKE` that has no
  effect would be worse than not writing one, because a reader would believe it. Enforcement is
  that no `UPDATE` or `DELETE` statement against the table exists in `marketplace.py`, asserted
  by Property 18's source check, and the upgrade path is the same non-superuser role NG3 already
  records.
- **No self-approval (R21.1) and the second-admin rule (R21.3).** Both are questions about other
  rows (`users` of this organisation) at decision time, which is `check_action`'s job.

### This schema was compiled, not just written

Both files above were applied to a throwaway PostgreSQL 16 database on top of the existing
001-015, three times in succession, and then probed. What that established, so a reader does not
have to take the DDL on trust:

- **It applies.** 15 tables, 54 indexes, `pg_trgm` and both trigram indexes created. The
  self-referential composite foreign key inside `CREATE TABLE` is legal, which was the one piece
  of this schema that needed checking rather than reasoning about.
- **It re-applies.** The second and third passes emitted only `NOTICE … already exists,
  skipping` and no error, which is R29.2 demonstrated rather than asserted. The two new
  `organisations` columns came back with `false` and `365`.
- **The constraints refuse what they are supposed to.** A second live owner, a duplicate live
  membership, a case-folded duplicate name, a child row whose organisation disagrees with its
  parent's, a `deleted` status without a timestamp, an 81-character name, a 4,001-character
  body, a short moderation reason, an unknown group role, capability, reaction key, listing
  status or billing period, a sixth attachment, an eleventh document, a non-hex digest, a
  retention value of 7 days, a `published` listing with no external identifier, a 199-character
  methodology, a lower-case currency code, a period ending before it starts, a `saas_reported`
  figure with no source timestamp, an `approved` decision with no fingerprint, a `published`
  decision with no external identifier, a failed publication with no reason, and a repeated
  reaction — every one was refused by the named constraint.
- **And it accepts what it is supposed to.** A draft listing with an empty methodology, a
  methodology of exactly 200 characters, a reply inside its own group, a bulk parent decision
  with a null listing, and a group taking the name of a deleted one.
- **The two plans that carry a latency figure use the intended index.** The poll:

  ```
  Limit
    ->  Index Scan using uq_chat_messages_group_id on chat_messages m
          Index Cond: ((group_id = 1) AND (id > 0))
          Filter: (org_id = 1)
  ```

  and the review queue, which comes out index-only:

  ```
  Index Only Scan using idx_listings_queue on strategy_listings l
        Index Cond: (org_id = 1)
  ```

  Neither is a measurement — R10.3 and R23.6 still need the benchmarks in Testing Strategy — but
  it does settle that the access path the figures depend on is the one PostgreSQL chooses.

---

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of
a system-essentially, a formal statement about what the system should do. Properties serve as the
bridge between human-readable specifications and machine-verifiable correctness guarantees.*

These are the properties, not the test cases. Each one is implemented by a single
`hypothesis`-driven test in `tests/test_prop_*.py`, the convention this repository already
follows in 21 files.

The acceptance-criteria prework classified every criterion, and the consolidation that produced
this list is worth stating: the prework marked well over a hundred criteria as property-testable,
and most of them were the same property arriving under a different requirement number. What
collapsed:

- The nine criteria that say "a non-member gets 404" (R1.9, R2.5, R3.18, R5.5, R8.10, R8.11,
  R10.7, R13.1, R13.8, R14.3) are one property with the access path as a generated dimension.
- The eight criteria that name a capability in a refusal (R1.8, R3.3, R3.4, R3.7, R3.9, R6.7,
  R7.5, R9.13) are one matrix property over `check_group_action`.
- The six that constrain group ownership (R2.9, R3.2, R3.13, R3.16, R3.17, R4.4) are one
  stateful property, because the interesting failure is a *sequence* that ends with two owners,
  not a single transition.
- The four count caps (R2.7, R8.5, R9.12, R17.8) are one parameterised invariant.
- The eleven marketplace status criteria (R19.1, R19.4, R20.6-R20.12, R27.1, R27.4-R27.6) are
  one sequence property over `ACTIONS`.
- The four leakage rules (R12.8, R16.11, R26.12, R28.10) are one property parameterised by
  (secret source, sink).

What was dropped as not a property at all: every latency and throughput figure (R10.1-R10.4,
R13.4, R23.6) — those are measurements, and running them 100 times tests the host, not the code;
the three inline-script behaviours (R10.5, R10.6, R10.11), which have no Python to drive and no
browser in this suite; and the repository facts (R29.5, R29.6, R29.12, R30.1, R30.2), which are
single assertions about files. Each appears in Testing Strategy under its honest test type.

### Property 1: A group always has exactly one owner

*For any* sequence of membership and ownership operations — add, remove, leave, appoint
administrator, revoke administrator, transfer ownership, platform-owner reassignment, archive,
delete, restore — applied in any order by any actors to any group, at the completion of every
operation in the sequence the group has exactly one live membership whose group role is `owner`,
and `chat_groups.owner_user_id` names that member.

**Validates: Requirements 3.2, 3.13, 2.9, 3.16, 3.17, 4.4**

### Property 2: A capability answer depends on the group alone, never on platform rank

*For any* group, any membership with any group role and any recorded capability subset, any
platform role rank from 1 to 5, and any action in `GROUP_ACTIONS`, `check_group_action` returns
`ok` exactly when the action's required capability is present in the set derived from that
membership's role and grant — and the answer is unchanged when only the platform rank changes,
except for the actions marked `platform_owner`.

**Validates: Requirements 3.3, 3.4, 3.7, 3.9, 3.14, 1.8, 6.7, 7.5, 9.13**

### Property 3: No control is rendered for an action the handler would refuse

*For any* group status, membership, capability subset and platform rank, the set of action keys
appearing as submittable controls in the rendered group view equals the set
`available_group_actions` returns for that viewer, and every one of them is accepted by
`check_group_action` for that same viewer.

**Validates: Requirements 3.15, 1.7, 23.4**

### Property 4: Reachability equals live membership, by every path

*For any* user and any group, the group's existence, its messages, its attachments, its threads,
its incremental updates and a search restricted to it are all readable exactly when that user
holds a live membership of that group in the session organisation — and every other combination,
including an ended membership, another organisation's user and every platform rank from 1 to 4,
receives 404 with the message `No such group.` (or `No such file.` on the attachment route),
with the platform-owner oversight set of R4 as the only exception.

**Validates: Requirements 1.9, 2.5, 3.18, 5.5, 8.10, 8.11, 10.7, 13.1, 13.8, 14.3**

### Property 5: A poll cursor returns every message exactly once

*For any* interleaving of message posts by any number of authors with incremental requests from
any number of viewers, for each viewer the concatenation of its response batches is strictly
increasing in message identifier, contains no identifier twice, and — once polling has caught up
— equals exactly the set of messages posted to that group, including those posted while the
viewer's updates were stopped and resumed from a held cursor.

**Validates: Requirements 10.8, 10.10, 5.7**

### Property 6: Read positions are monotonic and unread counts follow from them

*For any* sequence of group views, posts and stale re-opens, each member's stored read position
is the running maximum of every position ever submitted for that member and group; the unread
count for a member and group equals the number of messages in that group with an identifier
above that position whose author is not that member; and the chat badge equals the sum of those
counts over the member's live groups in the session organisation alone.

**Validates: Requirements 11.1, 11.2, 11.3, 11.4, 11.6, 11.7, 11.9**

### Property 7: A masked body reaches no reader outside its permitted set

*For any* message and any viewer, a body that has been deleted by its author or purged by
retention is absent from every rendered page, every update fragment, every search result and
every API response for every viewer including the group owner and the platform owner; a body
removed by moderation is present for exactly the group owner, the removing administrator and a
platform owner; and `BODY_SQL` and `visible_body` return the same answer for every input.

**Validates: Requirements 6.6, 7.1, 7.6, 7.7, 13.3, 16.7**

### Property 8: An author window is a total function of author, elapsed time and configuration

*For any* message, any acting user, any elapsed time and any configured edit or delete window
from 0 to 86,400 seconds, the edit or delete is permitted exactly when the acting user is the
author and the elapsed time is at most the configured window; a window of 0 permits nothing; and
every refusal names the window in whole minutes, or states that the operation is disabled.

**Validates: Requirements 6.1, 6.2, 6.5, 6.8, 6.9, 6.10**

### Property 9: The revision chain reconstructs every body a message ever had

*For any* sequence of edits to a message, the count of revision rows equals the count of
accepted edits, and replaying the revision bodies oldest-first followed by the current body
yields exactly the sequence of bodies the message held, each with its editor and timestamp.

**Validates: Requirements 6.3, 6.4**

### Property 10: Reaction state is the parity of its toggles

*For any* sequence of reaction submissions over any users, messages and reaction keys, a
reaction is recorded exactly when that (user, message, key) triple has been submitted an odd
number of times; no triple is ever recorded twice; a submission outside the six keys is refused
with 400 and changes nothing; and every rendered count equals the number of distinct users
holding that key for that message.

**Validates: Requirements 9.6, 9.7, 9.8, 9.9, 9.10**

### Property 11: A thread is exactly the reply-chain reachable set

*For any* forest of messages and reply references of any depth, the thread of a root message is
exactly the set of messages whose chain of reply references reaches that root, ordered by
timestamp ascending; the rendered thread count equals that set's size excluding the root; a
reply whose referenced message has been deleted, moderated or purged remains readable with a
placeholder in place of the excerpt; and a reference naming a message outside the group is
refused both by the handler and by the database.

**Validates: Requirements 9.1, 9.2, 9.3, 9.4, 9.5**

### Property 12: No count cap is ever exceeded

*For any* sequence of additions and removals, a group never holds more than 200 live members, a
message never holds more than 5 attachment rows, a group never holds more than 20 pins, and a
listing never holds more than 10 document rows — including when two additions at the cap are
submitted concurrently — and each refusal is a 409 (400 for the attachment cap) naming the cap.

**Validates: Requirements 2.7, 8.5, 9.12, 17.7, 17.8**

### Property 13: A rate limit admits exactly the events inside its window

*For any* limit in `LIMITS`, any configured threshold, and any sequence of timestamped actions
by one user, the action is accepted exactly while the count of that user's qualifying actions
inside the window is below the configured threshold; every refusal is a 429 naming a positive
whole-second delay; a refused action writes no message, attachment, group or membership row; the
verdicts are unchanged by the client address; and they are identical for every platform rank
including `owner`.

**Validates: Requirements 15.1, 15.2, 15.3, 15.4, 15.5, 15.6, 15.7, 15.8, 15.10**

### Property 14: The retention sweep purges exactly the aged set and is idempotent

*For any* set of messages with any ages, any organisation retention horizon from 30 to 3,650
days, and any set of deleted groups with any deletion ages, one sweep run purges exactly the
messages older than their organisation's horizon and the groups deleted longer ago than the
grace period; every message row survives with its purge marker; a second run over an unchanged
horizon purges nothing further and leaves every row set identical to the first run's result; and
one audit row per affected group records the horizon, the count and the run timestamp.

**Validates: Requirements 16.4, 16.7, 16.8, 16.9, 7.7**

### Property 15: Paging a history or a result set loses and repeats nothing

*For any* message history of any size and any search result set of any size, walking the pages
through the rendered paging control yields each row exactly once, in the declared order
(timestamp then identifier ascending for a history, timestamp descending for search), and the
concatenation equals the full ordered set; no page exceeds its limit (100 messages, 200 update
rows, 50 search results); and every search excerpt is at most 200 characters and contains the
matched text case-insensitively.

**Validates: Requirements 5.7, 5.8, 10.3, 13.1, 13.5, 13.6**

### Property 16: A notification audience is derived, and a repeat never doubles it

*For any* message body containing any mix of handles — live members, active non-members,
other-organisation users, the author, and `@all` — the notified set is exactly the live members
the body mentions minus the author, plus every live member minus the author when the poster is
the group owner or an administrator and the body carries `@all`; a mention of an active
non-member produces a rendered hint and no notification; re-running the notification step for
one message any number of times leaves at most one row per recipient per kind; and a member with
both delivery channels off receives no row.

**Validates: Requirements 12.1, 12.2, 12.3, 12.4, 12.5, 12.6, 12.7, 12.11, 28.1, 28.2**

### Property 17: Every status a listing holds was reached through the declared table

*For any* sequence of marketplace actions attempted by any actors against a listing, the stored
status is always one of the eight declared values; each accepted action set the status its
`ACTIONS` row declares and appended exactly one decision row whose `from_status` and `to_status`
match the change; replaying the decision chain from the first row reconstructs the status
history exactly; no action leaves `archived`; and the derived resubmission count equals the
number of accepted `resubmit` actions.

**Validates: Requirements 19.1, 19.4, 19.5, 20.6, 20.7, 20.8, 20.10, 20.11, 20.12, 22.1, 27.1, 27.4, 27.5, 27.6, 27.8**

### Property 18: Nothing becomes publicly visible without a matching approval

*For any* listing in any status with any decision and publication history, listing content is
transmitted to the Publication_Interface only when the status is `approved` and the fingerprint
of the current reviewable content equals the fingerprint on the most recent `approved` decision;
a listing holds the status `published` only when a confirmation naming an external listing
identifier was recorded; any edit to any reviewable field, document or figure of an approved
listing moves it to `draft` with an `approval_revoked` decision while retaining the earlier
`approved` row; and no `UPDATE` or `DELETE` against `listing_decisions` exists in the module.

**Validates: Requirements 22.3, 22.4, 22.6, 22.7, 24.1, 24.2, 26.5, 19.3**

### Property 19: The fingerprint moves for every meaningful change and for no other

*For any* reviewable content mapping, `fingerprint` returns the same digest for the same input
every time; changing, adding or removing any one of the ten field values, any document digest or
name, or any figure changes the digest; re-ordering documents or figures does not; and two
content mappings that differ only in trailing whitespace, line endings or runs of blank lines
produce the same digest, while no pair of distinct mappings produces the same digest through
separator ambiguity.

**Validates: Requirements 22.2, 22.8**

### Property 20: A listing is never reviewed by the person who wrote it

*For any* listing and any acting user whose platform rank is at least 4, the approve, reject and
request-changes actions are refused when the acting user is the Listing_Creator, for every
platform role including `owner`; where the organisation holds no other active account of rank at
least 4, the refusal is a 409 stating that a second `admin` account is required; where one
exists, it is a 403 stating that a listing is reviewed by somebody other than its creator; and
in both cases the status and the decision history are unchanged.

**Validates: Requirements 21.1, 21.2, 21.3, 21.7, 21.8**

### Property 21: No approval is recorded against text the compliance gate has not seen

*For any* listing and any sequence of field edits and gate runs, an `approved` decision is
recorded only when the stored compliance result's fingerprint equals the fingerprint of the
current reviewable content and that result carries no blocking finding; a blocking finding
refuses with 400 naming every finding's rule key and leaves the status unchanged; and the
persisted disclaimer of an approved listing carries the ASCI text from `compliance.py` exactly
once.

**Validates: Requirements 25.1, 25.2, 25.3, 25.4, 25.8**

### Property 22: Concurrent decisions resolve to exactly one

*For any* pair of status-changing actions submitted concurrently for one listing, exactly one is
applied, the other is refused with 409 naming the status found at write time, exactly one
decision row is appended, and the resulting status is the one the winning action declares.

**Validates: Requirements 20.15, 20.13, 20.14**

### Property 23: Publication state is a function of the attempt rows

*For any* set of publication and withdrawal attempt rows and any listing status, the derived
Publication_State is one of the five declared values and is determined entirely by those rows,
the listing status and the owning job row; no column on any listing holds it; a suspended
listing whose newest withdrawal is unconfirmed derives `withdrawal_unconfirmed`; and an
exhausted publication job derives `attempts_exhausted` while the status stays `approved`.

**Validates: Requirements 19.7, 19.8, 26.9, 26.10, 27.2, 27.3**

### Property 24: An absent publication interface refuses and explains, never simulates

*For any* approved listing, while `PUBLICATION_INTERFACE` holds no implementation for the
target, the publication job transmits nothing, fails with a message naming the Marketplace_Target
write API, every name in `PUBLICATION_ENV` and the listing identifier, leaves the status
`approved`, appends one publication row per attempt, and renders no `Published` state — and
repeated publish actions for one listing and one approved fingerprint produce exactly one job
row.

**Validates: Requirements 26.1, 26.2, 26.3, 26.4, 26.6, 26.13**

### Property 25: Only the creator edits, and only while the listing is editable

*For any* listing status and any acting user, a reviewable field edit is accepted exactly when
the acting user is the Listing_Creator and the status is `draft` or `changes_requested`; a
non-creator is refused with 403 naming the creator, including at ranks `admin` and `owner`; and
any other status is refused with 409 naming that status.

**Validates: Requirements 17.9, 20.3, 20.4, 20.5, 27.8**

### Property 26: A field bound is the same bound in Python and in PostgreSQL

*For any* listing field value of any length, any pricing triple, any measurement period and any
scope, the Python validator and the column `CHECK` agree on whether the value is acceptable; a
refusal is a 400 naming the field, the bound and the submitted length or value; a draft may hold
an empty value for a field whose lower bound is non-zero, while a submission is refused with 400
naming every absent Required_Field; and no accepted value is ever stored truncated or coerced.

**Validates: Requirements 17.4, 17.6, 18.5, 18.6, 18.7, 20.1, 20.2**

### Property 27: A request's organisation comes from the session and nothing else

*For any* chat or marketplace route, any session organisation and any organisation identifier
injected as a path, query or form parameter, the response is identical to the request without
the injected value and no row of another organisation is read or written; and for any attempt to
write a child row whose `org_id` disagrees with its parent's, PostgreSQL refuses the write.

**Validates: Requirements 14.1, 14.2, 14.4, 14.9, 24.6, 29.4**

### Property 28: Every value from a person is escaped before it enters a response

*For any* group name, group description, message body, member display name, attachment file
name, listing field value or decision note containing markup, quotes, angle brackets or
non-ASCII text, the rendered page contains the escaped form and never the raw string, on every
page and in every update fragment this feature serves.

**Validates: Requirements 30.5, 8.9, 17.10, 22.5**

### Property 29: No secret and no message body reaches a sink that should not hold it

*For any* generated message body, credential value or DSN, no notification title or body, no
audit row, no job error, no rendered page and no log record produced by either module contains
it; a credential absence is reported by naming the configuration variable only.

**Validates: Requirements 12.8, 16.11, 26.12, 28.10**

### Property 30: Every rendered count is derived at request time

*For any* count, status or age this feature renders, mutating the underlying rows directly in
the database and re-requesting the page changes the rendered value accordingly, with no process
restart and no cache invalidation.

**Validates: Requirements 30.8, 1.10, 11.4, 19.5, 23.2, 23.7**

### Property 31: A failure inside a multi-row write leaves no trace of it

*For any* multi-row write this feature performs — a group creation, an ownership change, a
message post with attachments and mentions, a status change with its decision row and
notification, a bulk decision — and any point of failure inside it, no row written by that
operation survives in any of its tables.

**Validates: Requirements 29.14**

### Property 32: Applying the migrations again changes nothing

*For any* number of consecutive `migrate.run()` calls against a database holding generated chat
and marketplace rows, every call succeeds, the catalogue of tables, columns, constraints and
indexes after the last call equals the catalogue after the first, and no application row is
added, changed or removed.

**Validates: Requirements 29.1, 29.2, 29.13**

---

## Error Handling

Three surfaces, and which one a failure lands on is a design decision rather than an
implementation detail, because it decides whether a person ever hears about it.

1. **A synchronous HTTP refusal.** Raised as `HTTPException` from the rule function, with the
   status the requirement names. Nothing is written. This is where every authorisation,
   validation, cap, window and rate-limit answer lands, and `check_group_action` /
   `check_action` are the only places the status and the sentence are chosen.
2. **A job failure.** The handler raises; `jobs.fail` records the message, schedules the
   exponential backoff and, at `max_attempts`, moves the row to `failed`, where it is listed at
   `/admin/jobs` with a retry control. This is for a condition that a later attempt could
   resolve.
3. **A job refusal.** The handler records an outcome row, notifies somebody and returns
   normally, so the job is `done`. This is for a condition no retry can resolve, where burning
   five attempts would bury the reason under a backoff.

### Which failures retry, and which need a person

| Failure | Surface | Behaviour | Requirement |
| --- | --- | --- | --- |
| Missing capability, wrong group role, non-member, non-creator | HTTP 403 / 404 | nothing written; the message names the capability, the owner or `No such group.` | R3.7, R3.8, R3.18, R20.5, R21.1 |
| Group archived; status outside an action's `from_statuses`; archival of a published listing | HTTP 409 | nothing written; `status_hint` gives the status its own sentence | R5.4, R20.14, R27.7 |
| Concurrent status change lost the race | HTTP 409 | the claiming `UPDATE` matched no row; the message names the status found at write time | R20.15 |
| Unique-violation on `uq_chat_groups_name`, `uq_chat_members_live`, `uq_chat_members_one_owner`, `uq_chat_pins` | HTTP 409 | `psycopg.errors.UniqueViolation` is caught per constraint name and translated into the requirement's sentence. Never a 500: these are the concurrency outcomes the indexes exist to produce, so the index is the check and the handler is its messenger | R1.4, R2.3, R3.2, R9.12 |
| CHECK violation | HTTP 500 | deliberately *not* translated. Every CHECK in 016 and 017 mirrors a Python bound that refuses first, so a CHECK violation means the Python bound and the column disagree — a bug, and a 500 with a stack trace is the right outcome for one. Properties 13 and 26 exist to make this unreachable | R17.4, R5.3 |
| Upload outside the allow-list, signature mismatch, over the size cap | HTTP 415 / 415 / 413 | `storage.StorageError` carries the sentence; the transaction never opens, so no row and no object survive | R8.2, R8.3, R8.4 |
| Compliance blocking finding at submission or approval | HTTP 400 | the rule keys are named; the status is unchanged; the stored gate result is updated so the reviewer sees why | R25.2 |
| Rate limit exceeded | HTTP 429 | retry delay in whole seconds; at most one audit row per user, limit and hour | R15.1-R15.9 |
| Publication: no implementation registered | job **failure** | raises naming the write API, `MARKETPLACE_API_BASE_URL`, `MARKETPLACE_API_TOKEN` and the listing; retries five times, then `failed`; the listing stays `approved`; every active admin is notified; the derived state is `attempts_exhausted` | R26.2, R26.8, R26.9 |
| Publication: a required configuration variable absent | job **failure** | same, naming the absent variable only, never its value | R26.13, R26.12 |
| Publication: transport error, timeout, non-2xx from the target | job **failure** | retried with the existing backoff; one `listing_publications` row per attempt with the reason | R26.8, R26.10 |
| Publication: the listing is no longer `approved` | job **failure** | R24.2 says "fail that job", and the condition is genuinely recoverable inside the backoff window — a suspended listing can be restored, a withdrawn approval re-granted | R24.2 |
| Publication: the fingerprint moved since approval | job **refusal** | a `refused` row, a notification to the reviewer, the job completes. A retry cannot help: a fresh review produces a new approval, a new fingerprint, a new idempotency key and therefore a new job | R22.6, R24.1 |
| Withdrawal unconfirmed after exhaustion | job **failure**, then a truthful derived state | the listing stays `suspended` and renders as `Suspended, withdrawal unconfirmed` rather than as withdrawn | R27.2 |
| Retention sweep: storage backend unavailable while deleting objects | job **failure** | raises, retries; the sweep is idempotent, so the retry resumes rather than repeating | R16.8 |
| Retention sweep: a storage object already absent | neither | treated as already purged, logged at debug, the row's `purged_at` is still set. An object that is gone is the state the sweep was trying to reach | R16.7, R16.8 |
| Activity digest: notification write fails | job **failure** | retried; the `dedupe_key` makes the retry produce no duplicate | R12.6, R12.7 |
| Unregistered job kind | job **failure** | `jobs.run_one` fails it loudly and it appears at `/admin/jobs` — which is the detection mechanism for forgetting `_HANDLER_MODULES` | R29.7 |

### Three honest holes

**Re-publishing after exhaustion needs the jobs page, not the publish button.** R26.4 fixes the
idempotency key at (listing identifier, approved fingerprint), and `jobs.enqueue` returns the
*existing* row for a known key. So once a publication job has exhausted its attempts, pressing
`Publish` again returns the dead row and queues nothing. That is the correct reading of R26.4 —
the alternative, mixing an attempt counter into the key, would let one approval be transmitted
twice — so the design does not work around it. Instead, while the derived state is
`attempts_exhausted`, the publication control renders as a link to that job at `/admin/jobs`,
where `POST /jobs/{id}/retry` resets the attempts and re-queues the same payload. The one path
that legitimately produces a new key is a fresh approval, which is also the only path that
should.

**The exhaustion notification is best-effort.** R26.9's notification is sent from inside the
handler on its final attempt, identified by `job["attempts"] >= job["max_attempts"]`. If the
worker process dies instead, `jobs.reap` marks the row `failed` without the handler running and
no notification is written. The derived `attempts_exhausted` state reads the jobs row rather
than the notification, so the screens stay truthful; only the nudge is lost. Closing the hole
properly needs a reconciliation sweep over failed jobs, which is a new handler for a rare case
and is recorded here rather than built.

**An attachment object can be orphaned.** `storage.save_stream` writes the bytes before the
transaction that records the row commits, because the digest and byte count it returns are
columns of that row. If the process dies between the two, the object exists with no row: the
retention sweep scans rows, so it will never find it. The mitigation is a best-effort
`storage.delete` on the rollback path, and the residual exposure is bounded by R15.3's ten
uploads per ten minutes per user. A storage-side reconciliation (list keys under
`org/<id>/chat/`, delete those with no row) is the proper fix and is listed as not-done rather
than implied.

---

## Testing Strategy

### What the suite already is, and what this feature adds to it

`tests/` holds 46 modules, 42 of them test files and 21 of those `test_prop_*.py` driven by
`hypothesis`. The suite needs
a live PostgreSQL — `tests/test_growth.py`, `test_tasks.py` and `test_publishing.py` all call
`migrate.run()` — started by `scripts/dev_test_db.sh` and addressed through `GROWTH_DB_URL`.
`pytest.ini` puts the repository root on `sys.path` and scopes collection to `tests/`. No package
is added for any of this: `hypothesis` is already how this repository tests, and R29.6's
prohibition is on `growth_api/requirements.txt`, which stays six lines.

New files, and the existing file each one is modelled on:

| New file | Modelled on | Covers |
| --- | --- | --- |
| `tests/test_chat.py` | `tests/test_tasks.py` | the chat rule core and every write, grouped by the question each group answers |
| `tests/test_marketplace.py` | `tests/test_publishing.py` | the transition table, the fingerprint, the review flow, the publication seam |
| `tests/chat_strategies.py` | `tests/money_strategies.py`, `tests/nav_strategies.py` | `group_world()`, `membership_ops()`, `message_bodies()`, `poll_interleavings()` |
| `tests/marketplace_strategies.py` | `tests/saas_strategies.py` | `listing_content()`, `action_sequences()`, `figure_sets()` |
| `tests/test_prop_*.py` × 32 | the 21 existing property files | one file per property above, named after the property |
| `tests/test_chat_latency.py` | — (new shape) | the R10.1-R10.4 measurements, marked `slow` and excluded from the default run |

### The fixture shape, reused verbatim

`test_tasks.py` establishes it and it is copied rather than reinvented, because a second fixture
idiom in one suite is a second thing to learn:

```python
@pytest.fixture(scope="session", autouse=True)
def migrated():
    from growth_api.app import migrate
    migrate.run()

@pytest.fixture(autouse=True)
def clean(migrated):
    q("""TRUNCATE chat_groups, chat_group_members, chat_group_capabilities, chat_messages,
          chat_message_revisions, chat_attachments, chat_reactions, chat_pins,
          chat_read_positions, chat_oversight_reads, strategy_listings, listing_documents,
          listing_figures, listing_decisions, listing_publications, notifications,
          notification_preferences, jobs, audit_log, users RESTART IDENTITY CASCADE""")
    q("DELETE FROM organisations WHERE id > 1")
    auth.CURRENT_USER.set(None)
    yield
    auth.CURRENT_USER.set(None)
```

and the two helpers that make a unit test behave like a request:

- **`user(email, role, org_id, name)`** inserts a row shaped like `auth.session_user` returns,
  including `org_id`, so a function under test receives what a route would hand it.
- **`acting(u)`** sets `auth.CURRENT_USER`. Non-negotiable here: `auth.audit` reads the acting
  user from that contextvar, which `require_role` sets on the request path and nothing sets when
  a test calls `chat.post_message` directly. Without it every audit assertion in R16.10 and
  R28.7 passes vacuously against a NULL user — which is exactly the failure `test_tasks.py`'s
  docstring warns about.

`test_publishing.py` adds the second idiom this feature needs: a **recording stub in the empty
registry**. Its connector tests insert a callable into `publishing.CONNECTORS` for the duration
of a test and assert on what it was handed. `marketplace` tests do the same with
`PUBLICATION_INTERFACE`, which is how Property 18's "nothing was transmitted" is observable at
all, and the fixture removes the entry afterwards so the registry is empty again for the test
that asserts it is (R26.1).

### Property test conventions

Every property file carries the repository's header so a reader can get from a failure to the
requirement without opening the design:

```python
"""Property 5: a poll cursor returns every message exactly once.

Feature: growth-os-chat-and-marketplace
Property 5: A poll cursor returns every message exactly once
Validates: Requirements 10.8, 10.10, 5.7
"""
```

- **One property, one test.** Each of the 32 properties is implemented by a single
  `hypothesis`-driven test, as the existing files do.
- **At least 100 examples, and how that stays affordable with a database.** Pure-function
  properties (19 fingerprint, 7's `BODY_SQL`/`visible_body` agreement, 2's capability matrix,
  23's state derivation) run at `max_examples=300` with no database at all. Database-backed
  properties run at `max_examples=100` with the *world* built once in a module-scoped fixture
  and the generated input varying *inside* the example — the technique
  `test_prop_creator_isolation.py` already uses, and the reason its own counts could be raised.
  Three properties are the exception and run lower, with the count and the reason in the
  docstring: 22 (concurrency, two real connections per example, 30 examples), 32 (full
  `migrate.run()` per example, 10), and 14 (a seeded retention corpus, 25).
- **`deadline=None` and `suppress_health_check=[function_scoped_fixture, too_slow]`** on every
  database-backed property, matching the existing files, because a hypothesis deadline measures
  a round trip to PostgreSQL and fails on an unrelated hiccup.
- **Stateful sequences where the bug is a sequence.** Properties 1, 12, 13, 17 and 10 generate
  an operation list and assert the invariant after every step rather than at the end, so the
  shrinker reports the shortest sequence that breaks it. That is the whole value for Property 1:
  "two owners" is never a single transition's fault.

### What is tested by something other than a property

| Claim | Test type | Shape |
| --- | --- | --- |
| R10.1-R10.4 latency and process capacity | benchmark, marked `slow` | 25 polling clients, 100 posts, p95 and max asserted; the other admin pages sampled under the same load |
| R10.3's index | plan assertion | `EXPLAIN (FORMAT JSON)` over the poll query against a 10,000-message group, asserting an index scan on `uq_chat_messages_group_id` and no sequential scan |
| R10.9 zero held connections | integration | drive K poll cycles, sleep past the interval, `SELECT count(*) FROM pg_stat_activity …`, assert zero; plus a statement-count assertion that the poll handler calls `db.q`/`db.one` exactly twice |
| R10.2's "exactly one mechanism" | source assertion | `chat.py` contains no `LISTEN`, `NOTIFY`, `StreamingResponse` or `EventSourceResponse` token. Cheap, and it fails the day somebody adds a stream for the best of reasons |
| R10.5, R10.6, R10.11 inline-script behaviour | example | the served page contains the idle threshold, the three-failure counter, the 10-second abort, the `Resume updates` and `Refresh` labels and the unconditional reload control. The behaviour itself is a manual check, recorded as such in the docstring rather than implied by a passing test |
| R13.4 search at a million messages | benchmark, marked `slow` | seeded corpus; records the two-character limitation of Components §5 |
| R23.6 queue at 10,000 listings | benchmark, marked `slow` | asserts the partial index is used |
| R29.1, R29.3, R29.5, R29.6, R29.12 | repository assertions | extend `tests/test_repo_state.py`; the migration-name, idempotency-marker and baseline-digest checks already cover the new files without being edited |
| R29.7 handler registration | example | after `jobs.register_handlers()`, every kind this feature enqueues is in `jobs.HANDLERS` |
| R14.7, R23.5, R24.3 route guards | enumeration test | walk `chat.router` and `marketplace.router`, assert every route carries `require_role` at the expected floor. A new route added without a guard fails this, which is the point |
| R19.2 status labels | example | the label map is total over the eight statuses and injective |
| R11.8, R18.10 | example | one assertion each; single-value claims |

### What a failure should tell you

Two deliberate choices about diagnosis, both learned from the existing modules:

- **`check_group_action` and `check_action` return a `Decision`, not a bool.** Tests assert on
  `(ok, status, message)` together, so a refusal that is right for the wrong reason — 403 where
  the requirement says 409 — fails. `tasks.check_transition` returns `(bool, str)` and its
  callers choose the status; chat cannot do that, because four different statuses are mandated
  for four different refusals of the same action.
- **Every no-change guarantee is asserted as a snapshot comparison.** R3.7, R3.8, R3.16 and
  R21.1 all say "and SHALL leave X unchanged". The tests snapshot the five row sets before the
  refused request and compare afterwards, rather than asserting on one field somebody
  remembered. This is what catches a handler that refuses *after* writing.

---

## What this design deliberately does not do

Each entry is a thing a reader might reasonably expect to find here, with the reason it is
absent and what would have to exist first.

**The five publishing connectors.** `publishing.CONNECTORS` stays empty and this feature adds no
entry to it (NG1). Each of YouTube, Instagram, X, Reddit and Telegram needs a developer
application created and reviewed under VyomQuant's own accounts, and none of those credentials
exists or can be created from this repository; acceptance criteria written against them could
not be verified. The approval gate they sit behind is already built, and a connector arriving
later needs no change to it. The same reasoning produced `PUBLICATION_INTERFACE` in this
feature: an empty registry whose absence yields an explanatory refusal rather than a simulated
success.

**The Publication_Interface implementation.** Zero implementations on day one (R26.1). The SaaS
write API does not exist, so the honest shape is a registry whose miss names the missing API and
the two environment variables, leaves the listing at `approved`, and renders no `Published`
state for anything. What has to exist first: an authenticated write endpoint on the
Marketplace_Target, `MARKETPLACE_API_BASE_URL` and `MARKETPLACE_API_TOKEN`.

**Row-level security.** Not enabled on the fifteen new tables, and not because it was
forgotten. `growth-api` connects as the cluster superuser, which bypasses RLS unconditionally,
so a `ENABLE ROW LEVEL SECURITY` in 016 would produce the appearance of enforcement and none of
the substance — the worst of the available outcomes, because a reader would stop looking. What
this feature does instead is make the isolation checkable without RLS: the organisation comes
from the session only (R14.1), it is in the predicate of every statement, and the composite
foreign keys to `chat_groups (org_id, id)` and `strategy_listings (org_id, id)` make a row whose
organisation disagrees with its parent's *unwritable*. Moving `growth-api` to a non-superuser
role and then enabling RLS stays the documented upgrade path (NG3), and it gets easier rather
than harder because of those keys.

**Migrating the pre-existing tables to organisation scope.** `contacts`, `drafts`, `affiliates`,
`payments` and the 264 lines of views in `010_views.sql` stay global (NG2, R29.13). That
migration is a project with its own reconciliation plan against live money rows. The
consequence, stated rather than glossed: Growth OS still cannot host a second organisation, and
no screen this feature adds says otherwise. Every table this feature adds is organisation-scoped
anyway, so the feature is not what is blocking it.

**A public marketplace storefront.** Under A1 the public surface belongs to the SaaS. Growth OS
serves listing content only to authenticated users of the owning organisation (R24.3), and the
guarantee it offers is one-directional: nothing unapproved is ever *transmitted*. What the SaaS
renders after accepting a listing is outside this repository, and no screen here claims to know.

**A separate direct-message feature.** A group with two members is a private conversation, so
there is no second messaging entity (NG4).

**Automatic publication of an approved listing.** No policy flag makes an approved listing
publish itself (NG4). `publishing.py` has `auto_publish_enabled` because an outbound social post
is reversible; a public strategy listing carrying performance figures is the case where the
second deliberate action is the point.

**Any held-open transport.** No WebSocket, no Server-Sent Events, no `LISTEN`/`NOTIFY`, no
long-poll. A2 and R10.9 settle it, the arithmetic is in Architecture, and a source-level
assertion keeps it settled. This is the one entry here that is a *refusal* rather than a
deferral: on this host, with this data layer, the stream is not a future enhancement, it is a
different data layer.

**A full-text search index.** Trigram rather than `tsvector`, because R13.2 asks for
case-insensitive substring matching over bodies and file names and `to_tsvector` matches lexemes.
The two-character minimum of R13.9 is below what a trigram index can serve, which is recorded as
a limitation in Components §5 rather than hidden behind a p95 that will not hold.

**A reviewer-claiming queue.** `under_review` is absent from the eight stored statuses (A13)
because nothing in this feature claims a listing for a named reviewer, and a status with no
writer is a status that lies. If claiming is wanted, it is an assignment on the queue, not a
ninth listing status.

**A stored publication state, a stored fingerprint and a stored unread count.** All three are
derived at request time (R19.7, R30.8). A stored derived value needs a writer on every path that
could change it, and the first writer anybody forgets is the one that leaves an approval looking
valid against changed content. The cost is a few extra statements per page, which the statement
budget in Architecture accounts for.

**Mobile push, third-party chat bridges, end-to-end encryption, voice, video and screen
sharing.** All out of scope (NG4). In-app notifications and the existing transactional email are
the delivery channels.

**A sixth Compose service, a scheduler, a worker process and a new Python package.** The
retention sweep and the activity digest are `jobs.handler` registrations reached by the existing
`POST /jobs/run` tick (R29.7); outbound HTTP is `urllib` as `integrations.py` already
establishes; `docker-compose.yml` keeps its five services (R29.5) and
`growth_api/requirements.txt` keeps its six lines (R29.6).
