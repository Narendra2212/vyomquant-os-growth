# Requirements Document

## Introduction

This feature builds the two remaining buildable modules of the VyomQuant Growth OS expansion
(`docs/growth-os-expansion.md`, modules three and five of the original brief):

1. **Organisational group chat** — membership-scoped group conversations inside Growth OS, with
   attachments, replies, mentions, reactions, pinned messages, search, unread counts, a precise
   group permission hierarchy, and retention and audit rules.
2. **Strategy marketplace administrative approval** — submission, review and approval governance
   for strategy listings, with an immutable decision history and a publication seam towards the
   separate VyomQuant trading SaaS.

Both modules are additive to the existing FastAPI service in `growth_api/`: cookie sessions and
`auth.require_role` for access control, `orgs.require_org` for tenant scoping, `jobs` for
background work, `notify` for notifications, `storage` for binary objects, `audit_log` for the
audit trail, and server-rendered HTML for every page.

### Why these two and not the connectors

The expansion's remaining work was three items: the five social publishing connectors, group
chat, and the marketplace approval layer. The connectors cannot be built here at all — each one
needs a developer application created and reviewed under VyomQuant's own accounts, and none of
those credentials exist or can be created from this repository. They are recorded in Non-Goals
with their prerequisites rather than specified. Chat is buildable with no external dependency.
The marketplace approval layer is buildable under one documented ownership assumption (A1), and
the governance requirement it exists to satisfy — no unapproved strategy becomes publicly
visible — is fully enforceable inside Growth OS under that assumption.

### Honest limits

- **Tenant-ready, not multi-tenant.** Every table this feature adds carries `org_id NOT NULL`
  and every query filters on the organisation read from the session. The pre-existing tables
  (`contacts`, `drafts`, `affiliates`, `payments` and the views in `010_views.sql`) remain
  global, so Growth OS still cannot host a second organisation. This feature does not change
  that, and no screen it adds describes the platform as multi-tenant.
- **No real-time transport exists.** There is no WebSocket endpoint, no event-stream endpoint,
  no `LISTEN`/`NOTIFY` use and no client framework in this repository. "Real-time" is therefore
  resolved into a measured visibility latency with a bounded set of permitted mechanisms (A2).
  Every latency figure in this document is a target to be measured, not a property the transport
  provides for free.
- **The marketplace listing surface is not here.** Under A1 Growth OS owns submission and
  approval; the public storefront stays in the SaaS. Growth OS can guarantee that nothing
  unapproved is ever *sent* for public listing. Growth OS cannot guarantee what the SaaS renders
  once a listing has been accepted, and no screen claims otherwise.
- **Publication is a seam with no implementation on day one.** The SaaS write API does not exist
  yet. The publication path is specified as an interface that refuses with an explanatory message
  naming what is missing, in the same shape as the empty `publishing.CONNECTORS` registry. A
  listing waits at `approved` instead of being reported as published.
- **Platform owner oversight is real access, so it is audited and disclosed.** The platform-level
  owner can read any group for recovery and governance purposes. Every such read writes an audit
  row, and the group's own members can see that oversight reads happened.
- **Two of the thirty requirements are detailed to a higher standard than the other 28.**
  Requirements 3 and 10 have each been through an individual detailing pass, in which every
  criterion was re-examined for an unnamed actor, an unmeasurable bound, an unstated failure path
  or an unstated no-change guarantee, and rewritten where one was found. That pass is what caught
  the contradiction between A2 and Requirement 10: A2 permitted a held-open per-viewer event
  stream and a poll interval of up to 3 seconds, and neither can meet Requirement 10's own
  latency and process-capacity figures on this host. A2 now names one permitted mechanism, the
  1-to-2-second interval the arithmetic requires, and R10.9 as the observable bound that rules
  the stream out. The remaining 28 requirements carry the precision of the initial authoring pass
  only. They are not known to be wrong, but they have not had that scrutiny, and a reader should
  expect looser bounds and unstated failure paths in them. This is a known difference in rigour
  between sections of one document, stated here rather than left for a reader to discover.

### Normative language

Every acceptance criterion uses one EARS pattern: `THE <system> SHALL`, `WHEN <trigger>`,
`WHILE <state>`, `IF <condition> THEN`, `WHERE <option>`, or a combination in the clause order
`WHERE → WHILE → WHEN/IF → THE → SHALL`. System names, role names, status names, capability
names and every numeric bound used in a criterion are defined in the Glossary or in Assumptions.
HTTP status codes name the response Growth OS returns to the requester.

---

## Non-Goals

These are explicitly out of scope. Each entry records why, and what would have to exist first.

### NG1. The five social publishing connectors

`publishing.CONNECTORS` is empty, a test asserts the registry stays empty, and this feature adds
no entry to it. The five platforms and the prerequisites each one needs before any requirement
can be written:

| Platform | Prerequisites that do not exist in this repository |
| --- | --- |
| YouTube | A Google Cloud project with YouTube Data API v3 enabled, an OAuth client and a configured consent screen, Google verification for publishing to a channel the application does not own, `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`, `YOUTUBE_OAUTH_REDIRECT_URI`, a `SOCIAL_TOKEN_KEY` for encrypting the stored refresh token, and a `social_accounts` table. An upload costs 1,600 units of a 10,000-unit default daily quota. |
| Instagram | A reviewed Meta app, a Business or Creator account linked to a Facebook Page, and Content Publishing API permissions. The API has no draft endpoint. |
| X | A paid API tier with media upload plus post scopes, and app credentials. The API has no draft endpoint. |
| Reddit | A registered Reddit application, a refresh token for the posting account, and per-subreddit rule compliance that the API does not report in advance. |
| Telegram | A bot created through BotFather, a bot token, and the bot promoted to administrator of the target channel. |

Each platform needs a developer application created and reviewed under VyomQuant's own accounts.
Those applications cannot be created from this repository, so writing acceptance criteria for the
connectors would produce requirements that cannot be verified. The approval gate they sit behind
is already built (`publishing.py`), and a connector arriving later needs no change to it.

### NG2. Migrating the pre-existing tables to organisation scope

`contacts`, `drafts`, `affiliates`, `payments`, the commission uniqueness indexes, the
token-addressed creator portal and the 264 lines of views in `010_views.sql` stay global. That
migration is a project with its own reconciliation plan against live money rows, and it is
blocker B1 in `docs/growth-os-expansion.md`. This feature's tables are organisation-scoped; this
feature changes no pre-existing table's scope.

### NG3. Row-level security

PostgreSQL row-level security is not in place anywhere, including on the tables this feature
adds. `growth-api` connects as the cluster superuser, which bypasses RLS unconditionally, so
enabling RLS without also changing the connection role would produce the appearance of
enforcement and none of the substance. Isolation in this feature is enforced in the query layer,
with the organisation identifier read from the session. Moving `growth-api` to a non-superuser
role and then enabling RLS is a documented pre-existing upgrade path, not this feature's work.

### NG4. Other exclusions

- **A public marketplace storefront inside Growth OS.** Under A1 the public surface belongs to
  the SaaS. Growth OS serves listing content only to authenticated users of the owning
  organisation.
- **A separate direct-message feature.** A group with two members covers a private conversation,
  so no second messaging entity is specified.
- **Cross-organisation groups.** Every group belongs to exactly one organisation.
- **End-to-end encryption, voice calls, video calls and screen sharing.**
- **Mobile push notifications and third-party chat bridges** (Slack, Chatwoot, Telegram). In-app
  notifications and the existing transactional email are the delivery channels.
- **Automatic publication of approved listings.** Publication stays an explicit administrator
  action; no organisation policy flag makes an approved listing publish itself.
- **A write-capable SaaS database connection.** `SAAS_READONLY_DSN` stays read-only. Options (b)
  and (c) of the marketplace ownership decision are not built.

---

## Assumptions

Each assumption resolves something the original brief left open. Each one is recorded so it can
be revisited without re-reading the acceptance criteria to work out what was assumed.

**A1. Marketplace ownership (unresolved decision, assumed).** The product owner has not answered
the ownership question. This document assumes option (a) of `docs/growth-os-expansion.md` §4
decision 2: **Growth OS owns strategy submission and approval, and approved listings are pushed
to the SaaS through a new authenticated write API that the SaaS team builds.** Consequences
written into the requirements: the listing rows live in Growth OS; the approval decision is made
and recorded in Growth OS; the outbound push is an interface with no implementation on day one
that refuses with an explanatory message; `SAAS_READONLY_DSN` is used for reads only. If the
product owner chooses option (b) or (c), Requirement 26 is the requirement that changes, and
Requirements 17 to 25 and 27 to 28 survive in option (b) and are dropped in option (c).

**A2. Chat update transport and latency.** "Real-time" is resolved to: a message posted by one
member becomes visible in another member's open group view within **3 seconds at the 95th
percentile and within 10 seconds in every measured case**. Exactly one mechanism is permitted,
**an incremental fetch repeated at an interval of 1 to 2 seconds**. No WebSocket support, no
client framework and no build step are required, and the form degrades to a manual page reload
when inline script does not run. Three points are recorded because an earlier version of this
assumption decided them differently:

- **Server-Sent Events, and every other held-open per-viewer stream, are ruled out.** The reason
  is the data layer: in `growth_api/app/db.py`, `q` and `one` open and close one PostgreSQL
  connection per statement with no pool, and `tx()` is the only multi-statement connection
  holder. Production is a single uvicorn worker on a 2 GB / 2 vCPU host shared with PostgreSQL,
  n8n, Caddy and listmonk. A `LISTEN`/`NOTIFY`-fed stream needs one connection and one request
  slot held open per viewer for that viewer's whole session; 25 viewers would consume the
  process, and the data layer does not offer a held connection in the first place. R10.9 turns
  this from a design preference into an observable bound: zero Growth OS PostgreSQL connections
  open at any sampled moment with no Growth OS request in flight.
- **The interval is 1 to 2 seconds, and the upper bound tightened from 3 seconds by arithmetic
  rather than by preference.** Visibility latency is the poll wait plus the answer time, so at a
  3-second interval the 95th percentile lands near 3.15 seconds and R10.1's 3-second target is
  unreachable whatever the server does. The 1-second floor stops a tight loop buying latency at
  the cost of the process-capacity bound in R10.4.
- **This revises an earlier working assumption.** Blocker B6 in `docs/growth-os-expansion.md`
  supposed that Server-Sent Events fed by PostgreSQL `LISTEN`/`NOTIFY` was the viable route on
  this stack. B6 is superseded on that point. Its wider observation, that this repository holds
  no real-time transport of any kind, still stands.

**A3. Message delivery indicators.** A server-rendered application has no client-side send queue,
so there is no honest "delivering" state: a message either reached the server, which the HTTP 2xx
response reports, or the submission failed. One delivery state, `Sent`, is therefore specified.
Per-recipient delivery receipts are not, because nothing below the read position could produce
them truthfully.

**A4. Read receipts are derived, not stored per message.** One stored read position per member per
group is enough to answer both "how many unread" and "who has seen this message", so per-message
read receipt rows are not stored. The per-message read count is derived from the read position
set, which also means a group's receipt data cannot drift out of agreement with its unread badge.

**A5. Threads are derived from reply references.** A message carries at most one reply reference.
A thread is the set of messages whose reply chain resolves to one root message. No thread entity
is stored, because a stored thread identifier needs a writer and would disagree with the reply
references the first time a reply is moved or removed.

**A6. Message edit and delete windows.** "Configurable rules" is resolved to two configuration
variables, both defaulting to **900 seconds (15 minutes)** with an accepted range of 0 to 86,400
seconds: the author edit window and the author delete window. A value of 0 disables author edits
or author deletes entirely. Moderation removal by a group administrator has no window, because
the content a moderator is removing is usually older than any author window.

**A7. Retention defaults.** "Retention policies" is resolved to: chat message retention defaults
to **365 days**, settable per organisation between 30 and 3,650 days; a deleted group is
recoverable by the platform owner for a **30-day** grace period and is purged after that. A
retention purge removes message bodies, revisions and attachment objects, and retains the message
row and an audit summary, so the fact that content existed and was purged survives the content.

**A8. Platform role floors.** Creating a group requires platform rank at least `editor` (2).
Participating in a group requires platform rank at least `viewer` (1) plus live membership of
that group, because chat is internal collaboration rather than outbound marketing. Marketplace
listing creation and editing requires rank at least `editor` (2). Every marketplace review,
publication, suspension and archival action requires rank at least `admin` (4). Platform-level
oversight and recovery actions require rank `owner` (5).

**A9. Platform rank does not grant group capabilities.** An organisation `admin` is not
automatically an administrator of a group that administrator is not a member of. Group
capabilities come from the group role and the capability grant. The single exception is the
platform owner's oversight and recovery set in Requirement 4, which is audited and disclosed.

**A10. Group ownership transfer is policy-gated and off by default.** `chat_ownership_transfer_enabled`
defaults to false, matching the safe-default convention of `organisations.auto_publish_enabled`
and `organisations.require_second_reviewer`. While the flag is false, only the platform owner can
move a group's ownership.

**A11. Re-added members see the full group history.** History belongs to the group rather than to
a membership interval, so a member removed and later re-added reads the whole history. A group
that needs a clean history gets a new group.

**A12. Chat content is internal and never leaves Growth OS.** Chat messages are not outbound
marketing, so the compliance gate and the `drafts` approval queue do not apply to posting a
message; the gate applies at the point chat text is copied into a draft or a listing, which is an
existing gate on an existing path. Chat email notifications carry the group name, the author name
and a link, and exclude message body text, so organisation conversation content is not handed to
a mail provider.

**A13. Marketplace status collapses, and why.** The brief's ten suggested statuses become eight
stored statuses:

- `Pending Approval` and `Under Review` collapse into one stored status, `pending_review`. Both
  mean the same thing about the listing: it is in the review queue and the creator cannot edit
  it. The difference between them is reviewer workload, and nothing in this feature claims a
  listing for a named reviewer, so `under_review` would be a status with no writer. A status
  nothing writes is a status that lies. If reviewer claiming is wanted later, it is an assignment
  on the queue, not a listing status.
- `Resubmitted` is a transition, not a state: the state after a resubmission is `pending_review`.
  The resubmission count is derived from the decision history and rendered alongside the status.
- Publication attempt progress (queued, in flight, failed with a reason) is a property of the
  publication attempt records and the job queue, derived for display rather than stored on the
  listing. A stored `publishing` status needs a writer in the same breath as an outbound call
  that may never confirm, which is how a dashboard comes to claim a listing that does not exist.
- `Draft`, `Changes Requested`, `Approved`, `Rejected`, `Published`, `Suspended` and `Archived`
  are kept, because each one has a distinct writer and a distinct consequence.

**A14. No self-approval exemption in the marketplace.** `tasks.py` exempts the platform owner
from its self-review refusal, because a one-person organisation would otherwise never close a
task. The brief forbids self-approval of marketplace listings explicitly, and a listing that
becomes publicly visible is exactly the case where a second pair of eyes is the point, so there
is no exemption here: an organisation with only one account of rank `admin` or above cannot
approve that account's own listings, and the refusal says so.

**A15. Performance figures are carried, never computed.** Every performance or backtesting figure
is stored with a provenance value of `creator_submitted` or `saas_reported` and a measurement
period. Growth OS performs no aggregation, no extrapolation and no derivation over those figures.

---

## Glossary

### Systems and components

- **Growth_OS**: The FastAPI service in `growth_api/`, its server-rendered admin pages, and its
  PostgreSQL database. The only component this feature adds code to.
- **Chat_Service**: The Growth_OS component that owns groups, memberships, messages, attachments
  on messages, reactions, pins, chat search and chat retention.
- **Marketplace_Service**: The Growth_OS component that owns strategy listings, the submission
  and review workflow, the review queue, the decision history and the publication records.
- **Notification_Service**: The existing notification system in `growth_api/app/notify.py`: one
  store, per-recipient de-duplication through `dedupe_key`, per-category preferences, an in-app
  inbox, an unread badge, `@mention` resolution, and transactional email whose recipient is
  resolved from `users.id`.
- **Job_Queue**: The existing durable queue in `growth_api/app/jobs.py`, ticked by `POST /jobs/run`
  from the n8n schedule every 15 minutes, with exponential backoff, idempotency keys, lease
  reaping and a per-job attempt limit (`jobs.max_attempts`, default 5).
- **Attachment_Store**: The existing binary storage boundary in `growth_api/app/storage.py`.
  Storage keys are derived as `org/<id>/<kind>/<yyyy>/<mm>/<uuid><ext>` and never supplied by a
  requester; the extension allow-list is corroborated against the file signature; the size cap is
  enforced while streaming (`MEDIA_MAX_UPLOAD_BYTES`, default 536,870,912 bytes); a SHA-256 digest
  is recorded on write.
- **Compliance_Gate**: `compliance.check()` in `growth_api/app/compliance.py`, including the
  blocking rule set, the ASCI disclaimer rule for public promotional content, and the prohibition
  on profit, return and win-rate claims.
- **Product_Facts**: `growth_api/app/data/product_facts.json`, the only permitted source of
  claims about VyomQuant.
- **Audit_Log**: The existing `audit_log` table and the `auth.audit(action, target, detail)`
  helper, surfaced at `/admin/activity`.
- **Retention_Sweep**: The Job_Queue handler this feature adds for chat retention and for purging
  groups whose deletion grace period has elapsed.
- **Publication_Interface**: The outbound seam through which an approved Listing is pushed to the
  Marketplace_Target. A registry of implementations keyed by target, empty until the SaaS write
  API exists, in the same shape as the empty `publishing.CONNECTORS`.
- **Marketplace_Target**: The separate VyomQuant trading SaaS that renders the public strategy
  marketplace. External to this repository.
- **Session_Org**: The organisation identifier returned by `orgs.require_org()`, read from the
  signed-in user's row. Never read from a path, query or form parameter.

### Roles

- **Platform_Role**: The existing user role in `auth.ROLE_RANK`, with ranks `viewer` = 1,
  `editor` = 2, `manager` = 3, `admin` = 4, `owner` = 5.
- **Platform_Owner**: A signed-in user whose Platform_Role is `owner`.
- **Platform_Admin**: A signed-in user whose Platform_Role rank is at least 4.
- **Group_Role**: A user's role within one Group. Exactly three values: `owner`,
  `administrator`, `member`.
- **Group_Owner**: The single holder of Group_Role `owner` in a Group. Full control of that
  Group: appoint and revoke Group_Administrators, every Group_Capability, ownership transfer
  where policy permits, archival, deletion.
- **Group_Administrator**: A holder of Group_Role `administrator` in a Group, acting within a
  recorded subset of Group_Capability values.
- **Group_Member**: A holder of Group_Role `member` in a Group. Participates, shares files and
  interacts; holds no Group_Capability.
- **Group_Capability**: One of exactly four named grants: `manage_members`, `manage_settings`,
  `moderate_messages`, `pin_messages`.
- **Live_Member**: A user whose membership of a Group has no end timestamp.
- **Listing_Creator**: The single user recorded as the author of a Listing.
- **Marketplace_Reviewer**: A signed-in user whose Platform_Role rank is at least 4, acting on a
  Listing that user did not create.

### Chat terms

- **Group**: One organisation-scoped conversation with a name, an optional description, a
  membership set, a Group_Status and a Message history.
- **Group_Status**: Exactly one of `active`, `archived`, `deleted`.
- **Group_View**: The rendered page showing one Group's Messages to one Live_Member.
- **Message**: One posted entry in a Group, holding a body of 1 to 4,000 characters, an author,
  a server-assigned timestamp, an optional reply reference and up to 5 Attachments.
- **Message_Revision**: One append-only record of a Message body replaced by an edit.
- **Attachment**: One stored object associated with a Message or a Listing, held through the
  Attachment_Store.
- **Read_Position**: The identifier of the most recent Message a given Live_Member has seen in a
  given Group.
- **Mention**: An `@handle` token in a Message body that `notify.mentioned_user_ids` resolves to
  an active user of the Session_Org.
- **Message_Edit_Window**: The configured number of seconds after posting during which the author
  may edit a Message. Default 900, accepted range 0 to 86,400.
- **Message_Delete_Window**: The configured number of seconds after posting during which the
  author may delete a Message. Default 900, accepted range 0 to 86,400.
- **Chat_Retention_Days**: The per-organisation number of days a Message body is retained.
  Default 365, accepted range 30 to 3,650.
- **Deletion_Grace_Period**: 30 days. The period during which a Platform_Owner may restore a
  deleted Group.
- **Reaction_Key**: One of exactly six values: `up`, `down`, `heart`, `celebrate`, `eyes`,
  `question`.

### Marketplace terms

- **Listing**: One organisation-scoped strategy marketplace submission owned by one
  Listing_Creator.
- **Listing_Status**: Exactly one of eight stored values: `draft`, `pending_review`,
  `changes_requested`, `approved`, `rejected`, `published`, `suspended`, `archived`.
- **Reviewable_Field_Set**: Exactly these ten fields of a Listing: strategy name, summary
  description, creator information, methodology description, performance figures, backtesting
  information, risk information, supporting documents, pricing information, disclaimer text.
- **Required_Field_Set**: The Reviewable_Field_Set entries that must be present before
  submission: strategy name, summary description, creator information, methodology description,
  risk information, pricing information, disclaimer text.
- **Content_Fingerprint**: A SHA-256 digest computed over the Reviewable_Field_Set values of a
  Listing in a declared field order.
- **Review_Decision**: One append-only record of a Listing_Status change, holding the acting user
  identifier, the previous status, the new status, a decision kind, the note text, the
  Content_Fingerprint at that moment and the decision timestamp.
- **Decision_Kind**: Exactly one of `submitted`, `changes_requested`, `resubmitted`, `approved`,
  `rejected`, `approval_revoked`, `published`, `suspended`, `restored`, `archived`,
  `creator_reassigned`.
- **Performance_Source**: Exactly one of `creator_submitted` or `saas_reported`.
- **Publication_Record**: One append-only record of a single Publication_Interface attempt,
  holding the attempt timestamp, the outcome, the external listing identifier on success and the
  failure reason on failure.
- **Publication_State**: The display value derived from the Publication_Record set for a Listing.
  Exactly one of `not_attempted`, `in_flight`, `confirmed`, `withdrawal_unconfirmed`,
  `attempts_exhausted`.

---

## Requirements

## Module 1 — Organisational group chat

### Requirement 1: Group creation and settings

**User Story:** As a team member, I want to create a named group with a description, so that a
piece of work has one conversation that the right people can find.

#### Acceptance Criteria

1. WHEN a signed-in user whose Platform_Role rank is at least 2 submits a Group name of 1 to 80
   characters after whitespace trimming, THE Chat_Service SHALL create a Group in the Session_Org
   with Group_Status `active` and SHALL record the submitting user as the Group_Owner.
2. IF a Group creation request carries a name that is empty after whitespace trimming or longer
   than 80 characters, THEN THE Chat_Service SHALL refuse the request with HTTP 400 and a message
   naming the 1-to-80-character limit and the submitted length.
3. IF a signed-in user whose Platform_Role rank is below 2 submits a Group creation request, THEN
   THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming the `editor` role.
4. IF a Group creation request carries a name equal, after whitespace trimming and
   case-folding, to the name of an existing Group in the Session_Org whose Group_Status is
   `active` or `archived`, THEN THE Chat_Service SHALL refuse the request with HTTP 409 and a
   message naming the existing Group.
5. THE Chat_Service SHALL accept a Group description of at most 500 characters and SHALL accept
   an absent description.
6. THE Chat_Service SHALL record for every Group the Session_Org, the name, the description, the
   creation timestamp, the creating user identifier, the current Group_Owner and the Group_Status.
7. WHEN a Group_Owner or a Group_Administrator holding `manage_settings` changes a Group name or
   description, THE Chat_Service SHALL persist the change and SHALL write an Audit_Log row
   recording the acting user identifier, the Group identifier and the changed field name.
8. IF a user who is neither the Group_Owner nor a Group_Administrator holding `manage_settings`
   submits a Group name or description change, THEN THE Chat_Service SHALL refuse the request with
   HTTP 403 and a message naming the `manage_settings` capability.
9. THE Chat_Service SHALL render a Group in a Group list only to Live_Members of that Group and to
   a Platform_Owner acting through the oversight actions of Requirement 4.
10. THE Chat_Service SHALL render for each Group in a member's Group list the Group name, the live
    member count, the timestamp of the most recent Message and the unread count defined in
    Requirement 11.

---

### Requirement 2: Group membership management

**User Story:** As a group owner, I want to control exactly who is in a group, so that a
conversation reaches the people it concerns and nobody else.

#### Acceptance Criteria

1. THE Chat_Service SHALL restrict the set of users who may be added to a Group to users whose
   `users.org_id` equals the Session_Org and whose `users.active` value is true.
2. IF a membership addition names a user outside the Session_Org or an inactive user, THEN THE
   Chat_Service SHALL refuse the request with HTTP 400 and the message `No such user in your
   organisation.`
3. WHEN a Group_Owner or a Group_Administrator holding `manage_members` adds a user to a Group,
   THE Chat_Service SHALL create a membership with Group_Role `member`, SHALL create one
   notification in category `chat` for the added user, and SHALL write an Audit_Log row recording
   the acting user identifier, the added user identifier and the Group identifier.
4. WHEN a Group_Owner or a Group_Administrator holding `manage_members` removes a Live_Member,
   THE Chat_Service SHALL set that membership's end timestamp, SHALL retain every Message that
   user posted, and SHALL write an Audit_Log row recording the acting user identifier, the removed
   user identifier and the Group identifier.
5. WHILE a user's membership of a Group holds an end timestamp, THE Chat_Service SHALL refuse that
   user every request for the Group, the Group's Messages, the Group's Attachments and search
   within the Group with HTTP 404 and the message `No such group.`
6. WHEN a user whose previous membership of a Group was ended is added to that Group again, THE
   Chat_Service SHALL create a new membership and SHALL render the Group's complete retained
   Message history to that user.
7. IF a membership addition would raise the Live_Member count of a Group above 200, THEN THE
   Chat_Service SHALL refuse the request with HTTP 409 and a message naming the 200-member cap.
8. WHEN a Group_Member or a Group_Administrator leaves a Group, THE Chat_Service SHALL set that
   membership's end timestamp.
9. IF a Group_Owner submits a request to leave a Group that holds at least one other Live_Member,
   THEN THE Chat_Service SHALL refuse the request with HTTP 409 and a message naming group
   ownership transfer and the Platform_Owner reassignment action as the two ways forward.
10. THE Chat_Service SHALL render the member list of a Group, with each member's display name and
    Group_Role, to every Live_Member of that Group.

---

### Requirement 3: Group permission hierarchy

**User Story:** As a group owner, I want a precise permission hierarchy, so that an administrator
can moderate without being able to take the group over and a member cannot change either.

#### Acceptance Criteria

1. THE Chat_Service SHALL record exactly one Group_Role for each membership of a Group, and SHALL accept as a Group_Role only the three values `owner`, `administrator` and `member`.
2. THE Chat_Service SHALL record exactly one Group_Owner per Group for each of the Group_Status values `active`, `archived` and `deleted`, and SHALL leave no Group holding zero Group_Owners or two or more Group_Owners at the completion of any request that changes a Group_Role, a membership or Group ownership.
3. THE Chat_Service SHALL recognise exactly four Group_Capability values and SHALL require exactly the named capability for each action: `manage_members` for adding a user to a Group and for removing a Live_Member (Requirement 2), `manage_settings` for changing a Group name or description (Requirement 1), `moderate_messages` for editing or removing a Message the acting user did not author (Requirements 6 and 7), `pin_messages` for pinning and unpinning a Message (Requirement 9).
4. THE Chat_Service SHALL grant the Group_Owner all four Group_Capability values, and SHALL reserve to the Group_Owner four further actions that are not Group_Capability values and that no Group_Capability grant can confer on a Group_Administrator or a Group_Member: appointing a Group_Administrator, revoking a Group_Administrator, archiving the Group and deleting the Group, with the single exception of the Platform_Owner oversight and recovery actions of Requirement 4.
5. WHEN a Group_Owner appoints a Live_Member of that Group as a Group_Administrator with a Group_Capability subset of 1 to 4 distinct values, THE Chat_Service SHALL set that membership's Group_Role to `administrator`, SHALL record the granted subset, the granting user identifier and the grant timestamp, and SHALL write an Audit_Log row recording the acting user identifier, the target user identifier and the granted subset.
6. WHEN a Group_Owner records for a Group_Administrator of that Group a Group_Capability subset of 1 to 4 distinct values, THE Chat_Service SHALL replace that administrator's recorded subset with exactly the submitted subset and SHALL write an Audit_Log row recording the acting user identifier, the target user identifier and the new subset.
7. IF a Group_Administrator submits an action whose required Group_Capability under criterion 3 is absent from that administrator's recorded subset for that Group, THEN THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming the missing Group_Capability, and SHALL leave that Group's settings, memberships, Group_Capability grants, Messages and pins unchanged.
8. IF a Group_Member submits a change of a Group_Role, a Group_Capability grant or Group ownership, THEN THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming the Group_Owner as the holder of that authority, and SHALL leave every Group_Role, every Group_Capability grant and the recorded Group_Owner of that Group unchanged.
9. WHILE a Group's Group_Status is `active`, THE Chat_Service SHALL permit every Live_Member of that Group, independently of that member's Group_Role and of whether that member holds any Group_Capability, to post a Message, upload an Attachment, reply to a Message, react to a Message, edit that member's own Message within the Message_Edit_Window, delete that member's own Message within the Message_Delete_Window, and search the Groups that member is a Live_Member of.
10. WHERE the organisation policy flag `chat_ownership_transfer_enabled` is true, WHEN a Group_Owner transfers Group ownership to another Live_Member of that Group, THE Chat_Service SHALL record that Live_Member as the Group_Owner of that Group.
11. WHILE the organisation policy flag `chat_ownership_transfer_enabled` is false, IF a user whose Platform_Role is not `owner` submits a change of a Group's ownership, THEN THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming the `chat_ownership_transfer_enabled` flag and the Platform_Owner reassignment action of Requirement 4, and SHALL leave the recorded Group_Owner unchanged.
12. THE Chat_Service SHALL default `chat_ownership_transfer_enabled` to false for every organisation, and SHALL treat an absent value of that flag as false.
13. WHEN Group ownership changes, by the transfer of criterion 10 or by the Platform_Owner reassignment of Requirement 4, THE Chat_Service SHALL set the new Group_Owner's Group_Role to `owner`, SHALL set the previous Group_Owner's Group_Role to `administrator` holding all four Group_Capability values, SHALL create one notification in category `chat` for each of the two users, and SHALL write an Audit_Log row recording both user identifiers and the Group identifier.
14. THE Chat_Service SHALL derive a user's Group_Capability set, at the moment each request is received, from that user's Group_Role and recorded Group_Capability grant for that Group alone, and SHALL grant no Group_Capability on the basis of Platform_Role rank (`viewer` 1, `editor` 2, `manager` 3, `admin` 4, `owner` 5), with the single exception of the Platform_Owner oversight actions of Requirement 4.
15. THE Chat_Service SHALL render on a Group_View exactly those controls whose required Group_Capability under criterion 3 the acting user holds for that Group, plus the four owner-reserved actions of criterion 4 where the acting user is that Group's Group_Owner, and SHALL omit every other control from the rendered page.
16. IF a Group_Owner submits an appointment of a Group_Administrator or a transfer of Group ownership naming a user who is not a Live_Member of that Group or naming the acting Group_Owner, THEN THE Chat_Service SHALL refuse the request with HTTP 400 and a message naming the required live membership of that Group, and SHALL leave every Group_Role and every Group_Capability grant of that Group unchanged.
17. WHEN a Group_Owner revokes every Group_Capability of a Group_Administrator, THE Chat_Service SHALL set that user's Group_Role to `member`, SHALL record an empty Group_Capability subset for that membership, and SHALL write an Audit_Log row recording the acting user identifier, the target user identifier and the resulting Group_Role.
18. IF a signed-in user who is not a Live_Member of a Group submits an action requiring a Group_Capability under criterion 3 or an owner-reserved action under criterion 4 in that Group, THEN THE Chat_Service SHALL refuse the request with HTTP 404 and the message `No such group.` for every Platform_Role rank from 1 to 5, with the single exception of the Platform_Owner oversight actions of Requirement 4.

---

### Requirement 4: Platform owner oversight and recovery

**User Story:** As the platform owner, I want oversight of every group and a recovery path, so
that a departed group owner, a deleted group or an abusive conversation is not beyond reach.

#### Acceptance Criteria

1. THE Chat_Service SHALL permit a Platform_Owner to list every Group in the Session_Org,
   including Groups whose Group_Status is `archived` or `deleted`, with the Group name, the live
   member count, the Message count, the creation timestamp, the Group_Owner display name and the
   Group_Status.
2. WHEN a Platform_Owner requests Message content of a Group that the Platform_Owner is not a
   Live_Member of, THE Chat_Service SHALL write an Audit_Log row with action `chat_oversight_read`
   recording the acting user identifier and the Group identifier before rendering the content.
3. WHILE at least one `chat_oversight_read` Audit_Log row exists for a Group, THE Chat_Service
   SHALL render on that Group's information screen, to every Live_Member, the count of oversight
   reads within the last 90 days and the timestamp of the most recent oversight read.
4. WHEN a Platform_Owner reassigns the Group_Owner of a Group to another Live_Member, THE
   Chat_Service SHALL persist the change, SHALL notify both users in category `chat`, and SHALL
   write an Audit_Log row recording both user identifiers and the Group identifier.
5. WHILE the elapsed time since a Group's deletion timestamp is at most the Deletion_Grace_Period,
   THE Chat_Service SHALL permit a Platform_Owner to restore that Group to Group_Status `active`
   with its Messages, memberships, Group_Capability grants and pinned Messages unchanged.
6. THE Chat_Service SHALL restrict every action in this requirement to a signed-in user whose
   Platform_Role is `owner`.
7. IF a signed-in user whose Platform_Role is not `owner` submits an action in this requirement,
   THEN THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming the `owner`
   role.
8. THE Chat_Service SHALL render oversight screens for the Session_Org only, so a Platform_Owner
   of one organisation reads no Group of another organisation.

---

### Requirement 5: Posting messages

**User Story:** As a group member, I want to post a message to a group, so that the people
working on something can discuss it where the files and decisions are.

#### Acceptance Criteria

1. WHEN a Live_Member submits a Message body of 1 to 4,000 characters after whitespace trimming to
   a Group whose Group_Status is `active`, THE Chat_Service SHALL persist the Message with the
   Session_Org, the Group identifier, the author identifier, the submitted body and a timestamp
   read from the database clock.
2. IF a Message submission carries a body that is empty after whitespace trimming and carries no
   Attachment, THEN THE Chat_Service SHALL refuse the request with HTTP 400 and the message
   `Write something or attach a file.`
3. IF a Message submission carries a body longer than 4,000 characters, THEN THE Chat_Service
   SHALL refuse the request with HTTP 400 and a message naming the 4,000-character limit and the
   submitted length.
4. WHILE a Group's Group_Status is `archived`, THE Chat_Service SHALL refuse every Message
   submission, Attachment upload, reaction and pin for that Group with HTTP 409 and a message
   naming the archived status.
5. WHILE a Group's Group_Status is `deleted`, THE Chat_Service SHALL refuse every request for that
   Group from a user whose Platform_Role is not `owner` with HTTP 404 and the message `No such
   group.`
6. THE Chat_Service SHALL render each Message with the author display name, the body and the
   timestamp formatted in the timezone named by `DISPLAY_TZ`.
7. THE Chat_Service SHALL order the Messages of a Group_View by timestamp ascending, and SHALL
   order Messages holding equal timestamps by Message identifier ascending.
8. THE Chat_Service SHALL render at most 100 Messages per Group_View page, with a control that
   loads the preceding page of that Group's history.

---

### Requirement 6: Editing and deleting one's own messages

**User Story:** As a message author, I want a short window to fix or withdraw what I posted, so
that a typo is correctable without the history becoming unreliable.

#### Acceptance Criteria

1. WHILE the elapsed time since a Message's timestamp is at most the Message_Edit_Window, THE
   Chat_Service SHALL permit that Message's author to replace the body with a body of 1 to 4,000
   characters.
2. IF an author submits an edit after the Message_Edit_Window has elapsed, THEN THE Chat_Service
   SHALL refuse the request with HTTP 409 and a message naming the window in whole minutes.
3. WHEN a Message body is replaced, THE Chat_Service SHALL append a Message_Revision holding the
   previous body, the editing user identifier and the edit timestamp.
4. THE Chat_Service SHALL render an edited Message with an `edited` marker and the timestamp of
   the most recent edit.
5. WHILE the elapsed time since a Message's timestamp is at most the Message_Delete_Window, THE
   Chat_Service SHALL permit that Message's author to delete the Message.
6. WHEN a Message is deleted by its author, THE Chat_Service SHALL retain the Message row with the
   deletion timestamp and the deleting user identifier, SHALL exclude the body, the
   Message_Revision bodies and the Attachment content from every rendered view, and SHALL render a
   placeholder naming the author display name and the deletion timestamp.
7. IF a user who is neither the Message author nor a holder of `moderate_messages` for that Group
   submits an edit or a deletion of a Message, THEN THE Chat_Service SHALL refuse the request with
   HTTP 403 and a message naming the author and the `moderate_messages` capability.
8. THE Chat_Service SHALL read the Message_Edit_Window and the Message_Delete_Window from
   configuration variables, each defaulting to 900 seconds and each accepting a value from 0 to
   86,400 seconds.
9. WHERE the Message_Edit_Window is configured as 0 seconds, THE Chat_Service SHALL refuse every
   author edit of a persisted Message with HTTP 409 and a message stating that editing is disabled
   for the organisation.
10. WHERE the Message_Delete_Window is configured as 0 seconds, THE Chat_Service SHALL refuse
    every author deletion with HTTP 409 and a message naming the `moderate_messages` capability as
    the remaining route to removal.

---

### Requirement 7: Moderation of group content

**User Story:** As a group administrator, I want to remove a message that should not be in the
group, so that the conversation stays usable without the removal being invisible.

#### Acceptance Criteria

1. WHEN a Group_Owner or a Group_Administrator holding `moderate_messages` removes a Message and
   supplies a reason of at least 10 characters, THE Chat_Service SHALL retain the Message row with
   the removal timestamp, the moderating user identifier and the reason, SHALL exclude the body,
   the Message_Revision bodies and the Attachment content from every member-facing view, and SHALL
   render a placeholder naming the removal and the removal timestamp.
2. IF a moderation removal carries a reason shorter than 10 characters, THEN THE Chat_Service
   SHALL refuse the request with HTTP 400 and a message asking for a reason of at least 10
   characters.
3. WHEN a Message is removed by moderation, THE Chat_Service SHALL create one notification in
   category `chat` for the Message author naming the Group and the reason.
4. WHEN a Message is removed by moderation, THE Chat_Service SHALL write an Audit_Log row
   recording the acting user identifier, the Group identifier, the Message identifier and the
   reason.
5. IF a user holding no `moderate_messages` capability for a Group submits a moderation removal in
   that Group, THEN THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming
   the `moderate_messages` capability.
6. THE Chat_Service SHALL render a moderated Message's retained body to the Group_Owner, to the
   moderating Group_Administrator and to a Platform_Owner, with the Audit_Log rule of Requirement
   4 applying to the Platform_Owner.
7. THE Chat_Service SHALL retain a moderated Message's row and reason until the
   Chat_Retention_Days horizon removes the Message.

---

### Requirement 8: Attachments and previews

**User Story:** As a group member, I want to share images, documents and videos in a group, so
that the material under discussion sits with the discussion.

#### Acceptance Criteria

1. WHEN a Live_Member uploads a file whose extension is present in the Attachment_Store allow-list
   and whose leading bytes corroborate the mapped MIME type, THE Chat_Service SHALL store the file
   through the Attachment_Store with a derived key and SHALL associate the stored object with one
   Message in that Group.
2. IF an uploaded file's extension is absent from the Attachment_Store allow-list, THEN THE
   Chat_Service SHALL refuse the request with HTTP 415 and a message naming the accepted
   extensions.
3. IF an uploaded file's leading bytes contradict the MIME type mapped from the extension, THEN
   THE Chat_Service SHALL refuse the request with HTTP 415 and a message naming the mismatch, and
   SHALL retain no stored object for that request.
4. IF an uploaded file's streamed byte count exceeds the Attachment_Store size cap, THEN THE
   Chat_Service SHALL refuse the request with HTTP 413 and a message naming the cap in whole
   megabytes, and SHALL retain no partial stored object.
5. IF a Message submission carries more than 5 Attachments, THEN THE Chat_Service SHALL refuse
   the request with HTTP 400 and a message naming the 5-attachment cap.
6. THE Chat_Service SHALL record for every Attachment the Session_Org, the Group identifier, the
   Message identifier, the uploading user identifier, the original file name, the stored MIME
   type, the byte length and the SHA-256 digest.
7. WHERE an Attachment's stored MIME type is `image/png`, `image/jpeg`, `image/webp` or
   `image/gif`, THE Chat_Service SHALL render an inline preview at a rendered width of at most 480
   pixels together with the file name.
8. WHERE an Attachment's stored MIME type is `video/mp4`, `video/quicktime`, `video/webm` or
   `video/x-m4v`, THE Chat_Service SHALL render an HTML video element whose source is the
   authenticated Attachment route.
9. THE Chat_Service SHALL render every other Attachment as the original file name, the byte length
   in whole kilobytes or whole megabytes, and a download control pointing at the authenticated
   Attachment route.
10. THE Chat_Service SHALL serve every Attachment through a route that re-checks, at request time,
    that the requester is a Live_Member of the Attachment's Group and that the Attachment's
    organisation equals the Session_Org.
11. IF a requester who is not a Live_Member of an Attachment's Group requests that Attachment,
    THEN THE Chat_Service SHALL respond with HTTP 404 and the message `No such file.`
12. THE Chat_Service SHALL serve every Attachment whose stored MIME type is outside the four image
    types named in criterion 7 with a `Content-Disposition: attachment` response header.

---

### Requirement 9: Replies, threads, reactions and pinned messages

**User Story:** As a group member, I want to reply to a specific message, react to one, and pin
the ones that matter, so that a busy group stays followable.

#### Acceptance Criteria

1. WHEN a Message is submitted with a reply reference naming a Message in the same Group, THE
   Chat_Service SHALL persist the reference and SHALL render, above the new Message, the
   referenced Message's author display name and an excerpt of at most 120 characters.
2. IF a reply reference names a Message outside the Group, a Message in another organisation, or
   an identifier that resolves to no Message, THEN THE Chat_Service SHALL refuse the request with
   HTTP 400 and the message `That message is not in this group.`
3. THE Chat_Service SHALL derive a thread as the set of Messages whose chain of reply references
   resolves to one root Message, and SHALL render a thread view ordered by timestamp ascending.
4. THE Chat_Service SHALL render on each root Message the count of Messages in that Message's
   thread.
5. WHERE a referenced Message has been deleted, moderated or purged by retention, THE
   Chat_Service SHALL render the reply with a placeholder in place of the excerpt and SHALL keep
   the reply readable.
6. THE Chat_Service SHALL accept exactly six Reaction_Key values: `up`, `down`, `heart`,
   `celebrate`, `eyes`, `question`.
7. THE Chat_Service SHALL record at most one reaction per Reaction_Key per user per Message.
8. WHEN a user submits a Reaction_Key already recorded for that user and that Message, THE
   Chat_Service SHALL remove that user's reaction for that Reaction_Key.
9. IF a reaction submission carries a value outside the six Reaction_Key values, THEN THE
   Chat_Service SHALL refuse the request with HTTP 400 and a message naming the accepted values.
10. THE Chat_Service SHALL render per Message, for each Reaction_Key holding at least one
    reaction, the Reaction_Key and the count of reacting users.
11. WHEN a Group_Owner or a Group_Administrator holding `pin_messages` pins a Message, THE
    Chat_Service SHALL record the pin with the pinning user identifier and the pin timestamp, and
    SHALL render pinned Messages, most recently pinned first, above the Message history in the
    Group_View.
12. IF a pin would raise the pinned Message count of a Group above 20, THEN THE Chat_Service
    SHALL refuse the request with HTTP 409 and a message naming the 20-pin cap.
13. IF a user holding no `pin_messages` capability for a Group submits a pin or an unpin in that
    Group, THEN THE Chat_Service SHALL refuse the request with HTTP 403 and a message naming the
    `pin_messages` capability.

---

### Requirement 10: Message visibility latency and process capacity

**User Story:** As a group member, I want a message from a colleague to appear while I am looking
at the group, so that a conversation does not require me to keep pressing refresh.

#### Acceptance Criteria

1. WHILE a Group_View is open for a Live_Member and that Group_View's update mechanism is running, THE Chat_Service SHALL make the body of a Message posted by another Live_Member of that Group present in that Group_View's rendered Message list within 3 seconds at the 95th percentile and within 10 seconds in every measured case, measured from the HTTP 2xx response of the posting request to the first moment that body is present, over at least 100 posted Messages with 25 Group_Views open against one Growth_OS process.
2. THE Chat_Service SHALL deliver every Group_View update through exactly one mechanism, an incremental Message request repeated at an interval of at least 1 second and at most 2 seconds measured between the server's receipt timestamps of consecutive requests from one Group_View, and SHALL close the HTTP response to every such request within 1 second of receiving that request.
3. THE Chat_Service SHALL answer an incremental Message request, returning at most 200 Messages of one Group newer than a supplied Message identifier, within 300 milliseconds at the 95th percentile and within 1 second in every measured case, measured server-side from request receipt to last response byte over at least 100 sampled requests against a Group holding 10,000 Messages.
4. WHILE 25 Group_Views are open against one Growth_OS process and each is issuing incremental Message requests at an interval of 2 seconds, THE Growth_OS SHALL serve every other admin page with a response time of at most 1 second at the 95th percentile and at most 3 seconds in every measured case, measured server-side from request receipt to last response byte over at least 50 sampled requests per page.
5. WHEN a Group_View has received no pointer, keyboard, scroll or focus event and no Message submission for 10 minutes measured from the most recent such event, THE Chat_Service SHALL stop that Group_View's incremental Message requests and SHALL render a control labelled `Resume updates`.
6. IF three consecutive incremental Message requests for a Group_View each fail to return an HTTP 2xx response within 10 seconds, THEN THE Chat_Service SHALL stop that Group_View's incremental Message requests, SHALL keep every Message already rendered in that Group_View visible, and SHALL render a control labelled `Refresh`.
7. THE Chat_Service SHALL re-check on every incremental Message request, at request time, that the requester is a Live_Member of the named Group and that the Group's organisation equals the Session_Org, and SHALL exclude from every update response every Message of every Group the requester is not a Live_Member of.
8. THE Chat_Service SHALL order the Messages of every update response by Message identifier ascending and SHALL include the identifier of the most recent Message in that response as the exclusive lower bound that the next incremental request for that Group_View supplies, so that repeated requests return each Message at most once per Group_View.
9. WHILE at least one Group_View is open, THE Growth_OS SHALL hold zero open PostgreSQL connections attributable to Growth_OS at every sampled moment at which no Growth_OS HTTP request is in flight, so that no Group_View holds a per-viewer `LISTEN`/`NOTIFY` connection, a per-viewer event stream or any other PostgreSQL connection between its incremental Message requests.
10. WHEN a viewer activates the `Resume updates` control of a Group_View, THE Chat_Service SHALL resume that Group_View's incremental Message requests and SHALL render every Message of that Group newer than the lower bound held at the moment those requests were stopped.
11. WHERE inline script does not run in the viewer's browser, THE Chat_Service SHALL render the Group's Messages held at page load and SHALL render a control that reloads the Group_View.

---

### Requirement 11: Unread counts and read indicators

**User Story:** As a team member, I want to see where I stopped reading and how much is new, so
that I can tell at a glance which conversations need attention.

#### Acceptance Criteria

1. THE Chat_Service SHALL store exactly one Read_Position per Live_Member per Group.
2. WHEN a Live_Member opens a Group_View, THE Chat_Service SHALL advance that member's
   Read_Position to the identifier of the most recent Message rendered in that view.
3. THE Chat_Service SHALL derive the unread count for a Live_Member and a Group as the number of
   Messages in that Group whose identifier is greater than that member's Read_Position and whose
   author is not that member.
4. THE Chat_Service SHALL render a chat badge holding the sum of the unread counts across every
   Group the signed-in user is a Live_Member of.
5. THE Chat_Service SHALL render, within a Group_View, a separator above the first Message whose
   identifier is greater than the acting member's Read_Position at page load.
6. WHERE a Group holds at most 25 Live_Members, THE Chat_Service SHALL derive from the
   Read_Position set and render, per Message, the count of Live_Members whose Read_Position is at
   or beyond that Message and the display names of those members.
7. WHERE a Group holds more than 25 Live_Members, THE Chat_Service SHALL render per Message only
   the count of Live_Members whose Read_Position is at or beyond that Message.
8. THE Chat_Service SHALL record and render exactly one delivery state for a Message, `Sent`, set
   when the posting request returns HTTP 2xx.
9. THE Chat_Service SHALL render the chat badge value from the Session_Org's Groups only.

---

### Requirement 12: Mentions and chat notifications

**User Story:** As a team member, I want to be told when somebody names me or when a group I am
in has activity I have not read, so that I do not have to poll every group myself.

#### Acceptance Criteria

1. WHEN a Message body holds a Mention that resolves to a Live_Member of that Message's Group, THE
   Notification_Service SHALL create one notification in category `chat` of kind `chat_mention`
   for that member, excluding the Message author.
2. THE Chat_Service SHALL resolve Mentions through `notify.mentioned_user_ids` against the
   Session_Org only.
3. WHERE a Mention resolves to an active user of the Session_Org who is not a Live_Member of the
   Group, THE Chat_Service SHALL render a hint naming that user as not a member of the Group and
   THE Notification_Service SHALL create no notification for that user.
4. WHEN a Group_Owner or a Group_Administrator posts a Message holding the token `@all`, THE
   Notification_Service SHALL create one notification in category `chat` of kind `chat_broadcast`
   for every Live_Member of that Group, excluding the Message author.
5. IF a user who is neither the Group_Owner nor a Group_Administrator of a Group posts a Message
   in that Group holding the token `@all`, THEN THE Chat_Service SHALL render the token as plain
   text, THE Notification_Service SHALL create no `chat_broadcast` notification, and THE
   Chat_Service SHALL render a hint naming the Group_Owner and the Group_Administrator as the
   holders of that authority.
6. THE Notification_Service SHALL set a `dedupe_key` naming the Message identifier and the
   notification kind, so that repeated processing of one Message creates at most one notification
   per recipient per kind.
7. WHEN a Group holds at least one Message whose identifier is greater than a Live_Member's
   Read_Position and the most recent such Message is at least 10 minutes old, THE
   Notification_Service SHALL create at most one notification of kind `chat_activity` per member
   per Group per 60 minutes.
8. THE Notification_Service SHALL include in every category `chat` email the Group name, the
   author display name and a link to the Group_View, and SHALL exclude Message body text.
9. THE Notification_Service SHALL default category `chat` email delivery to off and in-app
   delivery to on.
10. THE Notification_Service SHALL resolve every category `chat` email recipient from `users.id`.
11. WHEN a Live_Member's `chat` category preference has in-app delivery and email delivery both
    off, THE Notification_Service SHALL create no chat notification for that member.

---

### Requirement 13: Searching chat history

**User Story:** As a team member, I want to search what was said and what was shared, so that a
decision from three weeks ago is findable.

#### Acceptance Criteria

1. WHEN a signed-in user submits a chat search query of at least 2 characters, THE Chat_Service
   SHALL return Messages from the Session_Org whose Group the requester is a Live_Member of,
   ordered by Message timestamp descending.
2. THE Chat_Service SHALL match a query against Message body text and Attachment file names, case
   insensitively.
3. THE Chat_Service SHALL exclude from search results every Message whose body has been deleted by
   its author, removed by moderation or purged by the Retention_Sweep.
4. THE Chat_Service SHALL return chat search results within 1 second at the 95th percentile for an
   organisation holding 1,000,000 Messages.
5. THE Chat_Service SHALL return at most 50 results per page, with a control that loads the next
   page.
6. THE Chat_Service SHALL render per result the Group name, the author display name, the Message
   timestamp and an excerpt of at most 200 characters holding the matched text.
7. WHERE a search request names a Group filter and the requester is a Live_Member of that Group,
   THE Chat_Service SHALL restrict results to that Group.
8. IF a search request names a Group filter naming a Group the requester is not a Live_Member of,
   THEN THE Chat_Service SHALL respond with HTTP 404 and the message `No such group.`
9. IF a search query is shorter than 2 characters, THEN THE Chat_Service SHALL refuse the request
   with HTTP 400 and a message naming the 2-character minimum.

---

### Requirement 14: Chat access control and tenant isolation

**User Story:** As the platform owner, I want it to be impossible for a user to reach a group they
were not added to, so that an organisation's conversations stay inside the group that holds them.

#### Acceptance Criteria

1. THE Chat_Service SHALL read the organisation identifier for every chat query from
   `orgs.require_org()`, which resolves the signed-in user's `users.org_id`.
2. IF a chat request carries an organisation identifier as a path, query or form parameter, THEN
   THE Chat_Service SHALL use the Session_Org in every query predicate and SHALL exclude the
   supplied value from every query predicate.
3. IF a requester who is not a Live_Member of a Group requests that Group, a Message in that
   Group, an Attachment in that Group, a thread in that Group or a search restricted to that
   Group, THEN THE Chat_Service SHALL respond with HTTP 404 and the message `No such group.`
4. THE Chat_Service SHALL include the Session_Org in the query predicate of every statement that
   reads or writes a Group, a membership, a Message, a Message_Revision, an Attachment, a
   reaction, a pin or a Read_Position.
5. IF an unauthenticated GET request reaches a chat page, THEN THE Growth_OS SHALL respond with
   HTTP 303 to `/login` carrying the requested path and query in the `next` parameter.
6. IF an unauthenticated request whose method is not GET reaches a chat handler, THEN THE
   Growth_OS SHALL respond with HTTP 401.
7. THE Growth_OS SHALL guard every chat route with `auth.require_role` at minimum role `viewer`,
   and every Group creation route at minimum role `editor`.
8. THE Growth_OS SHALL apply the existing same-origin check to every chat request whose method is
   not GET.
9. THE Chat_Service SHALL identify the acting user from the session cookie only, and SHALL accept
   no acting user identifier from a request parameter.
10. THE Chat_Service SHALL derive every chat Attachment storage key through the Attachment_Store
    from the Session_Org, a kind value and a generated identifier, so that no requester-supplied
    value reaches a storage path.

---

### Requirement 15: Rate limiting and spam protection

**User Story:** As the platform owner, I want chat abuse to be bounded, so that one account cannot
flood a group, fill the disk or bury a conversation.

#### Acceptance Criteria

1. IF a user submits more than 20 Messages within 60 seconds in one Group, THEN THE Chat_Service
   SHALL refuse the request with HTTP 429 and a message naming the retry delay in whole seconds.
2. IF a user submits more than 200 Messages within 3,600 seconds across the Session_Org, THEN THE
   Chat_Service SHALL refuse the request with HTTP 429 and a message naming the retry delay in
   whole seconds.
3. IF a user uploads more than 10 Attachments within 600 seconds, THEN THE Chat_Service SHALL
   refuse the request with HTTP 429 and a message naming the retry delay in whole seconds.
4. IF a user creates more than 5 Groups within 86,400 seconds, THEN THE Chat_Service SHALL refuse
   the request with HTTP 429 and a message naming the retry delay in whole seconds.
5. IF a user adds more than 100 memberships within 3,600 seconds, THEN THE Chat_Service SHALL
   refuse the request with HTTP 429 and a message naming the retry delay in whole seconds.
6. IF a submitted Message body is identical, after whitespace trimming, to that user's
   immediately preceding Message in the same Group and fewer than 30 seconds have elapsed since
   that preceding Message, THEN THE Chat_Service SHALL refuse the request with HTTP 429 and a
   message naming duplicate suppression.
7. THE Chat_Service SHALL count every rate limit against the acting user identifier and the
   Session_Org, independently of the client IP address.
8. THE Chat_Service SHALL read every limit in this requirement from a configuration variable whose
   default equals the value stated in this requirement.
9. WHEN a rate limit refusal occurs, THE Chat_Service SHALL write at most one Audit_Log row per
   acting user, limit name and hour, recording the acting user identifier, the limit name and the
   Group identifier where a Group applies.
10. THE Chat_Service SHALL apply every limit in this requirement to each Platform_Role, including
    `owner`.

---

### Requirement 16: Group archival, deletion, retention and audit

**User Story:** As the platform owner, I want groups to be closable and chat history to age out on
a stated schedule, so that the system does not hold conversation data forever by default.

#### Acceptance Criteria

1. WHEN a Group_Owner archives a Group, THE Chat_Service SHALL set the Group_Status to `archived`,
   SHALL keep the Group's Messages readable to every Live_Member, and SHALL write an Audit_Log row
   recording the acting user identifier and the Group identifier.
2. WHILE a Group's Group_Status is `archived`, THE Chat_Service SHALL permit the Group_Owner to set
   the Group_Status back to `active`.
3. WHEN a Group_Owner or a Platform_Owner deletes a Group, THE Chat_Service SHALL set the
   Group_Status to `deleted` with the deletion timestamp and the acting user identifier, SHALL
   exclude the Group from every member-facing view, and SHALL write an Audit_Log row recording the
   acting user identifier and the Group identifier.
4. WHEN the Deletion_Grace_Period has elapsed since a Group's deletion timestamp, THE
   Retention_Sweep SHALL remove that Group's Message bodies, Message_Revision bodies and
   Attachment objects, and SHALL write one Audit_Log row recording the Group identifier, the Group
   name, the purge timestamp and the count of Messages affected.
5. THE Chat_Service SHALL read Chat_Retention_Days from an organisation setting whose default is
   365 and whose accepted range is 30 to 3,650.
6. IF a Chat_Retention_Days value outside the range 30 to 3,650 is submitted, THEN THE
   Chat_Service SHALL refuse the change with HTTP 400 and a message naming the accepted range.
7. WHEN a Message's age exceeds the owning organisation's Chat_Retention_Days, THE
   Retention_Sweep SHALL remove that Message's body, that Message's Message_Revision bodies and
   that Message's Attachment objects, and SHALL retain the Message row with a retention marker and
   the purge timestamp.
8. THE Retention_Sweep SHALL run as a Job_Queue job, and a repeated run over an unchanged horizon
   SHALL remove no further content and SHALL produce the same result as the preceding run.
9. WHEN a Retention_Sweep run completes, THE Retention_Sweep SHALL write one Audit_Log row per
   affected Group recording the horizon in days, the count of Messages affected and the run
   timestamp.
10. THE Chat_Service SHALL write an Audit_Log row for each of: Group creation, Group name change,
    Group description change, membership addition, membership removal, Group_Role change,
    Group_Capability grant change, ownership transfer, archival, return to `active`, deletion,
    restoration, moderation removal, oversight read and retention purge; each row recording the
    acting user identifier, the Group identifier and the target user or Message identifier where
    one applies.
11. THE Chat_Service SHALL exclude Message body text from every Audit_Log row.
12. THE Chat_Service SHALL render the retention horizon in days and the Deletion_Grace_Period in
    days on the Group information screen of every Group.

---

## Module 2 — Strategy marketplace administrative approval

### Requirement 17: Listing creation and the reviewable field set

**User Story:** As a strategy creator, I want to prepare a listing with everything a reviewer
needs, so that a submission can be judged without a round of questions.

#### Acceptance Criteria

1. WHEN a signed-in user whose Platform_Role rank is at least 2 creates a Listing, THE
   Marketplace_Service SHALL persist the Listing with the Session_Org, that user as the
   Listing_Creator, the creation timestamp and Listing_Status `draft`.
2. THE Marketplace_Service SHALL record exactly one Listing_Creator per Listing.
3. THE Marketplace_Service SHALL hold exactly the ten Reviewable_Field_Set fields per Listing:
   strategy name, summary description, creator information, methodology description, performance
   figures, backtesting information, risk information, supporting documents, pricing information
   and disclaimer text.
4. THE Marketplace_Service SHALL enforce these field bounds: strategy name 1 to 120 characters;
   summary description 1 to 5,000 characters; creator information 1 to 2,000 characters;
   methodology description 200 to 10,000 characters; risk information 100 to 5,000 characters;
   backtesting information at most 10,000 characters; disclaimer text 1 to 2,000 characters.
5. THE Marketplace_Service SHALL record pricing information as an amount in minor currency units,
   an ISO 4217 currency code, and a billing period of exactly one of `one_time`, `monthly`,
   `quarterly` or `annual`.
6. IF a submitted Reviewable_Field value falls outside the bounds in criterion 4 or carries a
   billing period outside the four values in criterion 5, THEN THE Marketplace_Service SHALL
   refuse the request with HTTP 400 and a message naming the field, the bound and the submitted
   value length or value.
7. THE Marketplace_Service SHALL accept at most 10 supporting documents per Listing, each stored
   through the Attachment_Store under the existing extension allow-list, signature check and size
   cap.
8. IF a supporting document upload would exceed 10 documents for a Listing, THEN THE
   Marketplace_Service SHALL refuse the request with HTTP 409 and a message naming the cap.
9. THE Marketplace_Service SHALL prefill creator information from the Listing_Creator's user
   record and SHALL permit the Listing_Creator to replace that value while the Listing_Status is
   `draft` or `changes_requested`.
10. THE Marketplace_Service SHALL render the complete Reviewable_Field_Set, including every
    supporting document, on the Listing screen and on the review screen.
11. THE Marketplace_Service SHALL serve every supporting document through a route that re-checks
    at request time that the requester's organisation equals the Listing's organisation and that
    the requester is either the Listing_Creator or a user whose Platform_Role rank is at least 4.

---

### Requirement 18: Performance and backtesting data provenance

**User Story:** As the platform owner, I want every performance number on a listing to have a
stated source, so that Growth OS never becomes the author of a performance claim.

#### Acceptance Criteria

1. THE Marketplace_Service SHALL record a Performance_Source value of exactly
   `creator_submitted` or `saas_reported` with every performance figure and every backtesting
   figure held on a Listing.
2. THE Marketplace_Service SHALL store every `creator_submitted` figure exactly as submitted by
   the Listing_Creator.
3. THE Marketplace_Service SHALL derive every `saas_reported` figure only from data received
   through `POST /events` or read through `SAAS_READONLY_DSN`, and SHALL record the source
   timestamp with that figure.
4. THE Marketplace_Service SHALL present every performance figure and every backtesting figure as
   a stored value together with its Performance_Source, and SHALL perform no aggregation, no
   extrapolation, no interpolation and no derivation over those values.
5. WHERE a Listing holds a performance figure or a backtesting figure, THE Marketplace_Service
   SHALL require a measurement period with a start date and an end date, and an instrument or
   market scope of 1 to 200 characters.
6. IF a performance figure or a backtesting figure is submitted without a Performance_Source,
   without a complete measurement period, or without a scope, THEN THE Marketplace_Service SHALL
   refuse the request with HTTP 400 and a message naming each absent element.
7. IF a submitted measurement period holds an end date earlier than its start date, THEN THE
   Marketplace_Service SHALL refuse the request with HTTP 400 and a message naming both dates.
8. THE Marketplace_Service SHALL render next to every performance figure and every backtesting
   figure, on every screen and in every Publication_Interface payload, the Performance_Source and
   the measurement period.
9. THE Marketplace_Service SHALL accept a Listing holding no performance figure and no
   backtesting figure for submission, approval and publication.
10. THE Marketplace_Service SHALL render a Listing holding no performance figure with the text
    `No performance data supplied` rather than a computed or placeholder figure.

---

### Requirement 19: Listing status model

**User Story:** As an administrator, I want each listing to carry one honest status, so that
"approved" and "publicly visible" are distinguishable and nothing is reported that did not happen.

#### Acceptance Criteria

1. THE Marketplace_Service SHALL record exactly one Listing_Status per Listing from exactly these
   eight values: `draft`, `pending_review`, `changes_requested`, `approved`, `rejected`,
   `published`, `suspended`, `archived`.
2. THE Marketplace_Service SHALL render the eight Listing_Status values with exactly these
   labels: `Draft`, `Awaiting review`, `Changes requested`, `Approved`, `Rejected`, `Published`,
   `Suspended`, `Archived`.
3. THE Marketplace_Service SHALL treat exactly one Listing_Status, `published`, as publicly
   visible.
4. THE Marketplace_Service SHALL treat exactly one Listing_Status, `archived`, as terminal.
5. THE Marketplace_Service SHALL derive the resubmission count of a Listing as the number of
   Review_Decision records for that Listing whose Decision_Kind is `resubmitted`.
6. WHERE a Listing's resubmission count is at least 1 and the Listing_Status is `pending_review`,
   THE Marketplace_Service SHALL render the status label together with the resubmission count.
7. THE Marketplace_Service SHALL derive the Publication_State of a Listing from that Listing's
   Publication_Record set, and SHALL hold no Publication_State value on the Listing row.
8. THE Marketplace_Service SHALL render the Listing_Status and the derived Publication_State as
   two separate values on every screen showing a Listing.

---

### Requirement 20: Submission, review and resubmission workflow

**User Story:** As a strategy creator, I want a clear submission and revision loop, so that I know
what is being reviewed, what was asked for, and when I may edit again.

#### Acceptance Criteria

1. WHEN a Listing_Creator submits a Listing whose Listing_Status is `draft` and whose
   Required_Field_Set values are all present and within bounds, THE Marketplace_Service SHALL set
   the Listing_Status to `pending_review` within the submitting request and SHALL append a
   Review_Decision of Decision_Kind `submitted`.
2. IF a submission is attempted while a Required_Field_Set value is absent, THEN THE
   Marketplace_Service SHALL refuse the request with HTTP 400 and a message naming each absent
   field.
3. WHILE a Listing_Status is `draft` or `changes_requested`, THE Marketplace_Service SHALL accept
   Reviewable_Field_Set edits from the Listing_Creator.
4. WHILE a Listing_Status is `pending_review`, `approved`, `published`, `suspended` or
   `archived`, THE Marketplace_Service SHALL refuse every Reviewable_Field_Set edit with HTTP 409
   and a message naming the current Listing_Status.
5. THE Marketplace_Service SHALL refuse every Reviewable_Field_Set edit submitted by a user who is
   not the Listing_Creator with HTTP 403 and a message naming the Listing_Creator as the only
   editor, including when the acting user's Platform_Role is `admin` or `owner`.
6. WHEN a Marketplace_Reviewer approves a Listing whose Listing_Status is `pending_review`, THE
   Marketplace_Service SHALL set the Listing_Status to `approved` and SHALL append a
   Review_Decision of Decision_Kind `approved` holding the Content_Fingerprint.
7. WHEN a Marketplace_Reviewer requests changes on a Listing whose Listing_Status is
   `pending_review` and supplies a note of at least 20 characters, THE Marketplace_Service SHALL
   set the Listing_Status to `changes_requested` and SHALL append a Review_Decision of
   Decision_Kind `changes_requested` holding that note.
8. WHEN a Marketplace_Reviewer rejects a Listing whose Listing_Status is `pending_review` and
   supplies a note of at least 20 characters, THE Marketplace_Service SHALL set the Listing_Status
   to `rejected` and SHALL append a Review_Decision of Decision_Kind `rejected` holding that note.
9. IF a request-changes or reject action carries a note shorter than 20 characters, THEN THE
   Marketplace_Service SHALL refuse the request with HTTP 400 and the message `Give the creator a
   reason of at least 20 characters.`
10. WHEN a Listing_Creator resubmits a Listing whose Listing_Status is `changes_requested`, THE
    Marketplace_Service SHALL set the Listing_Status to `pending_review` and SHALL append a
    Review_Decision of Decision_Kind `resubmitted`.
11. WHEN a Listing_Creator reopens a Listing whose Listing_Status is `rejected`, THE
    Marketplace_Service SHALL set the Listing_Status to `draft` and SHALL retain every existing
    Review_Decision for that Listing.
12. WHEN a Listing_Creator or a Marketplace_Reviewer withdraws a Listing whose Listing_Status is
    `approved` for further changes, THE Marketplace_Service SHALL set the Listing_Status to
    `draft` and SHALL append a Review_Decision of Decision_Kind `approval_revoked`.
13. THE Marketplace_Service SHALL answer every question of whether an acting user may change a
    Listing_Status from one declared transition table, and SHALL render on every Listing screen
    exactly those status controls that the declared transition table permits for that acting user
    and that current Listing_Status.
14. IF an acting user submits a status change absent from the declared transition table for the
    current Listing_Status, THEN THE Marketplace_Service SHALL refuse the request with HTTP 403
    and a message naming the current Listing_Status and the permitted actions.
15. WHEN two status changes for one Listing are submitted concurrently, THE Marketplace_Service
    SHALL apply exactly one of the two and SHALL refuse the other with HTTP 409 and a message
    naming the Listing_Status found at write time.

---

### Requirement 21: Separation of duties in approval

**User Story:** As the platform owner, I want approval to be somebody else's decision, so that a
listing cannot be waved through by the person who wrote it.

#### Acceptance Criteria

1. IF the acting user is the Listing_Creator of the Listing under review, THEN THE
   Marketplace_Service SHALL refuse the approve, reject and request-changes actions with HTTP 403
   and a message stating that a listing is reviewed by somebody other than its creator.
2. THE Marketplace_Service SHALL apply criterion 1 to every Platform_Role value, including
   `admin` and `owner`.
3. WHERE the Session_Org holds no active user other than the Listing_Creator whose Platform_Role
   rank is at least 4, THE Marketplace_Service SHALL refuse approval of that Listing_Creator's
   Listings with HTTP 409 and a message stating that a second account with the `admin` role or
   above is required.
4. THE Marketplace_Service SHALL restrict the approve, reject, request-changes, publish, suspend,
   restore and archive actions to signed-in users whose Platform_Role rank is at least 4.
5. IF a signed-in user whose Platform_Role rank is below 4 requests the review queue or the review
   screen, THEN THE Growth_OS SHALL respond with HTTP 403.
6. THE Marketplace_Service SHALL restrict Listing creation and Reviewable_Field_Set editing to
   signed-in users whose Platform_Role rank is at least 2.
7. WHEN a Platform_Owner reassigns the Listing_Creator of a Listing, THE Marketplace_Service SHALL
   append a Review_Decision of Decision_Kind `creator_reassigned`, SHALL write an Audit_Log row
   recording both user identifiers and the Listing identifier, and SHALL apply criterion 1 to the
   new Listing_Creator.
8. THE Marketplace_Service SHALL render on the review screen the Listing_Creator display name and,
   WHERE the acting user is the Listing_Creator, a statement that the decision controls are
   withheld for that reason.

---

### Requirement 22: Immutable approval decision and feedback history

**User Story:** As an auditor, I want the complete decision history of a listing, so that who
approved what, when and against which content is answerable months later.

#### Acceptance Criteria

1. THE Marketplace_Service SHALL append exactly one Review_Decision record for every
   Listing_Status change, recording the acting user identifier, the previous Listing_Status, the
   new Listing_Status, the Decision_Kind, the note text, the Content_Fingerprint at that moment
   and the decision timestamp.
2. THE Marketplace_Service SHALL compute the Content_Fingerprint as a SHA-256 digest over the
   Reviewable_Field_Set values of the Listing in a declared field order.
3. THE Marketplace_Service SHALL expose Review_Decision records as read-only in every interface,
   and SHALL provide no interface that updates or removes a Review_Decision record.
4. THE Marketplace_Service SHALL retain every Review_Decision record for the lifetime of the
   Listing, including after the Listing_Status becomes `rejected` or `archived`.
5. THE Marketplace_Service SHALL render the complete Review_Decision history of a Listing, oldest
   first, on the review screen and on the Listing_Creator's own Listing screen, with the acting
   user display name, the Decision_Kind, the note text and the decision timestamp.
6. IF the Content_Fingerprint computed at publication time differs from the Content_Fingerprint
   recorded in the most recent `approved` Review_Decision, THEN THE Marketplace_Service SHALL
   refuse the publication with HTTP 409 and a message stating that the approved content changed
   and that a fresh review is required.
7. WHEN a Reviewable_Field_Set value of a Listing whose Listing_Status is `approved` changes, THE
   Marketplace_Service SHALL set the Listing_Status to `draft` and SHALL append a Review_Decision
   of Decision_Kind `approval_revoked` while retaining the earlier `approved` record.
8. THE Marketplace_Service SHALL render the Content_Fingerprint of each Review_Decision on the
   review screen, abbreviated to its first 12 hexadecimal characters.

---

### Requirement 23: Review queue and review screen

**User Story:** As an administrator, I want one queue of everything waiting on me and one screen
holding everything I need to decide, so that review is a task rather than an investigation.

#### Acceptance Criteria

1. THE Marketplace_Service SHALL serve a review queue listing every Listing in the Session_Org
   whose Listing_Status is `pending_review`, ordered by the timestamp of the most recent
   `submitted` or `resubmitted` Review_Decision ascending.
2. THE Marketplace_Service SHALL render per queue entry the strategy name, the Listing_Creator
   display name, the submission timestamp, the age in whole hours and the resubmission count.
3. THE Marketplace_Service SHALL render on the review screen the complete Reviewable_Field_Set,
   every Performance_Source and measurement period, the supporting document list, the most recent
   Compliance_Gate result and the complete Review_Decision history.
4. THE Marketplace_Service SHALL render on the review screen exactly those decision controls the
   acting user is permitted to perform under Requirements 20 and 21.
5. THE Growth_OS SHALL guard the review queue route and the review screen route with
   `auth.require_role` at minimum role `admin`.
6. THE Marketplace_Service SHALL render the review queue within 1 second at the 95th percentile
   for an organisation holding 10,000 Listings.
7. THE Marketplace_Service SHALL render the count of Listings whose Listing_Status is
   `pending_review` on the review queue navigation entry.
8. THE Marketplace_Service SHALL serve a Listing_Creator a screen listing that creator's own
   Listings with each Listing_Status, each derived Publication_State and the most recent decision
   note.

---

### Requirement 24: Public visibility gate

**User Story:** As the platform owner, I want it to be impossible for an unapproved strategy to
become publicly visible, so that governance is a property of the system rather than a habit.

#### Acceptance Criteria

1. THE Marketplace_Service SHALL restrict the set of Listings whose content the
   Publication_Interface may transmit to Listings whose Listing_Status is `approved` and whose
   most recent Review_Decision of Decision_Kind `approved` holds a Content_Fingerprint equal to
   the Listing's Content_Fingerprint at transmission time.
2. IF a publication job resolves a Listing whose Listing_Status is not `approved`, THEN THE
   Marketplace_Service SHALL fail that job with a message naming the Listing identifier and the
   current Listing_Status, and SHALL transmit no Listing content.
3. THE Growth_OS SHALL require an authenticated session for every route that renders Listing
   content, and SHALL guard every such route with `auth.require_role` at minimum role `viewer`.
4. IF an unauthenticated GET request reaches a marketplace page, THEN THE Growth_OS SHALL respond
   with HTTP 303 to `/login` carrying the requested path and query in the `next` parameter.
5. IF an unauthenticated request whose method is not GET reaches a marketplace handler, THEN THE
   Growth_OS SHALL respond with HTTP 401.
6. THE Marketplace_Service SHALL read the organisation identifier for every Listing query from
   `orgs.require_org()`, and SHALL exclude any organisation identifier supplied as a request
   parameter from every query predicate.
7. THE Marketplace_Service SHALL render the current Listing_Status label on every screen and in
   every notification that names a Listing.
8. THE Marketplace_Service SHALL apply the same-origin check to every marketplace request whose
   method is not GET.

---

### Requirement 25: Compliance gate over publicly visible listing text

**User Story:** As the platform owner, I want listing text that will be publicly visible to pass
the same compliance gate as every other outbound message, so that one new surface does not become
the gap in the fence.

#### Acceptance Criteria

1. THE Marketplace_Service SHALL submit every Reviewable_Field value that becomes publicly visible
   to the Compliance_Gate as public promotional content at submission and again before an
   `approved` Review_Decision is recorded.
2. IF the Compliance_Gate returns at least one blocking finding, THEN THE Marketplace_Service
   SHALL refuse the approval with HTTP 400 and a message naming each finding's rule key, and SHALL
   leave the Listing_Status unchanged.
3. WHEN the Compliance_Gate returns corrected text, THE Marketplace_Service SHALL persist the
   corrected text as the Listing value and SHALL render the correction on the review screen before
   a decision is recorded.
4. THE Marketplace_Service SHALL ensure the persisted publicly visible text of an `approved`
   Listing carries the ASCI disclaimer text held in `compliance.py`.
5. THE Marketplace_Service SHALL store the full Compliance_Gate result of the most recent run
   against each Listing and SHALL render that result on the review screen.
6. THE Marketplace_Service SHALL restrict every statement about VyomQuant that Growth_OS itself
   generates on a Listing screen, in a notification or in a Publication_Interface payload to
   statements present in Product_Facts.
7. THE Marketplace_Service SHALL exclude profit claims, return claims and win-rate claims from
   every text that Growth_OS itself generates.
8. WHEN a Listing_Creator edits a Reviewable_Field value after a Compliance_Gate run, THE
   Marketplace_Service SHALL run the Compliance_Gate again on the next submission, so that no
   approval is recorded against text the Compliance_Gate has not seen.

---

### Requirement 26: Publication interface to the SaaS marketplace

**User Story:** As an administrator, I want the push of an approved listing to the trading SaaS to
be an explicit, authenticated, retryable step that tells me the truth when the receiving API does
not exist yet.

#### Acceptance Criteria

1. THE Publication_Interface SHALL hold zero registered implementations until the
   Marketplace_Target write API exists.
2. IF no implementation is registered for the Marketplace_Target, THEN the publication job SHALL
   fail with a message naming the Marketplace_Target write API, the required configuration
   variable names and the Listing identifier, and THE Marketplace_Service SHALL leave the
   Listing_Status `approved`.
3. WHILE no implementation is registered for the Marketplace_Target, THE Marketplace_Service SHALL
   render the publication control together with the text naming the missing write API, and SHALL
   render no `Published` state for any Listing.
4. WHEN a Marketplace_Reviewer publishes a Listing whose Listing_Status is `approved`, THE
   Marketplace_Service SHALL enqueue exactly one publication job through the Job_Queue carrying an
   idempotency key derived from the Listing identifier and the approved Content_Fingerprint.
5. THE Marketplace_Service SHALL set the Listing_Status to `published` only WHEN the
   Publication_Interface returns a confirmation naming an external listing identifier, and SHALL
   append a Review_Decision of Decision_Kind `published` holding that identifier.
6. THE Publication_Interface SHALL transmit over HTTPS and SHALL authenticate using credentials
   read only from process environment variables.
7. THE Publication_Interface SHALL transmit each approved Listing with the approving
   Review_Decision identifier, the approved Content_Fingerprint and every performance figure's
   Performance_Source and measurement period.
8. THE Job_Queue SHALL retry a failed publication attempt with the existing exponential backoff up
   to that job's `max_attempts` value, whose default is 5.
9. WHEN a publication job's attempt limit is exhausted, THE Marketplace_Service SHALL leave the
   Listing_Status `approved`, SHALL derive the Publication_State `attempts_exhausted`, and THE
   Notification_Service SHALL create one notification in category `marketplace` for every active
   user in the Session_Org whose Platform_Role rank is at least 4.
10. THE Marketplace_Service SHALL append one Publication_Record per attempt holding the attempt
    timestamp, the outcome, the external listing identifier on success and the failure reason on
    failure.
11. THE Growth_OS SHALL issue only read statements over `SAAS_READONLY_DSN`.
12. THE Growth_OS SHALL exclude every Publication_Interface credential value from rendered pages,
    from error responses and from log records, and SHALL name only the configuration variable to
    check when a credential is absent.
13. IF a required Publication_Interface configuration variable is absent, THEN the publication job
    SHALL fail with a message naming that variable and THE Marketplace_Service SHALL leave the
    Listing_Status `approved`.

---

### Requirement 27: Suspension, withdrawal and archival

**User Story:** As an administrator, I want to pull a published listing out of public view and to
retire a listing, so that a problem found after approval has an immediate answer.

#### Acceptance Criteria

1. WHEN a Marketplace_Reviewer suspends a Listing whose Listing_Status is `published` and supplies
   a note of at least 20 characters, THE Marketplace_Service SHALL set the Listing_Status to
   `suspended`, SHALL append a Review_Decision of Decision_Kind `suspended` holding that note, and
   SHALL enqueue one withdrawal job through the Publication_Interface.
2. WHILE a withdrawal for a suspended Listing is unconfirmed, THE Marketplace_Service SHALL derive
   the Publication_State `withdrawal_unconfirmed` and SHALL render that Listing as `Suspended,
   withdrawal unconfirmed`.
3. WHEN the Publication_Interface confirms a withdrawal, THE Marketplace_Service SHALL append a
   Publication_Record recording the confirmation and SHALL render that Listing as `Suspended`.
4. WHEN a Marketplace_Reviewer restores a Listing whose Listing_Status is `suspended`, THE
   Marketplace_Service SHALL set the Listing_Status to `approved`, SHALL append a Review_Decision
   of Decision_Kind `restored`, and SHALL require the publication action of Requirement 26 to make
   the Listing publicly visible again.
5. WHEN a Listing_Creator archives a Listing whose Listing_Status is `draft`,
   `changes_requested` or `rejected`, THE Marketplace_Service SHALL set the Listing_Status to
   `archived` and SHALL append a Review_Decision of Decision_Kind `archived`.
6. WHEN a Marketplace_Reviewer archives a Listing whose Listing_Status is `approved` or
   `suspended`, THE Marketplace_Service SHALL set the Listing_Status to `archived` and SHALL append
   a Review_Decision of Decision_Kind `archived`.
7. IF archival is requested for a Listing whose Listing_Status is `published`, THEN THE
   Marketplace_Service SHALL refuse the request with HTTP 409 and a message requiring suspension
   first.
8. WHILE a Listing_Status is `archived`, THE Marketplace_Service SHALL refuse every
   Listing_Status change and every Reviewable_Field_Set edit with HTTP 409, and SHALL keep the
   Reviewable_Field_Set and the Review_Decision history readable to the Listing_Creator and to
   users whose Platform_Role rank is at least 4.
9. THE Marketplace_Service SHALL retain every archived Listing row, its supporting documents and
   its Review_Decision history, and SHALL apply no retention purge to marketplace records.

---

### Requirement 28: Marketplace notifications and audit trail

**User Story:** As an administrator, I want to be told when something is waiting on me, and as a
creator I want to be told what was decided, so that a submission does not sit unseen.

#### Acceptance Criteria

1. WHEN a Listing enters Listing_Status `pending_review`, THE Notification_Service SHALL create
   one notification in category `marketplace` of kind `listing_submitted` for every active user in
   the Session_Org whose Platform_Role rank is at least 4, excluding the acting user, within the
   submitting request.
2. THE Notification_Service SHALL set a `dedupe_key` naming the Listing identifier and the
   submission ordinal for every `listing_submitted` notification, so that repeated processing
   creates at most one notification per recipient per submission.
3. WHEN a Review_Decision of Decision_Kind `approved`, `rejected`, `changes_requested` or
   `approval_revoked` is appended, THE Notification_Service SHALL create one notification in
   category `marketplace` for the Listing_Creator naming the Decision_Kind and holding the note
   text.
4. WHEN a Review_Decision of Decision_Kind `published` is appended, THE Notification_Service SHALL
   create one notification in category `marketplace` for the Listing_Creator and one for the
   approving Marketplace_Reviewer.
5. WHEN a Review_Decision of Decision_Kind `suspended` is appended, THE Notification_Service SHALL
   create one notification in category `marketplace` for the Listing_Creator holding the
   suspension note.
6. THE Notification_Service SHALL deliver every marketplace notification according to the
   recipient's category `marketplace` preference, with in-app delivery on and email delivery off
   by default, and SHALL resolve every email recipient from `users.id`.
7. THE Marketplace_Service SHALL write an Audit_Log row for each of: Listing creation, submission,
   each Review_Decision, each publication attempt outcome, each withdrawal attempt outcome,
   suspension, restoration, archival and Listing_Creator reassignment; each row recording the
   acting user identifier, the Listing identifier and the resulting Listing_Status.
8. THE Marketplace_Service SHALL distinguish in the Audit_Log an individual decision from a bulk
   decision by recording the action name and the count of Listings in that action.
9. THE Growth_OS SHALL surface every marketplace Audit_Log row at `/admin/activity`.
10. THE Marketplace_Service SHALL exclude Publication_Interface credential values and
    `SAAS_READONLY_DSN` values from every Audit_Log row and every notification.

---

## Cross-cutting requirements

### Requirement 29: Schema, repository invariants and reuse of existing components

**User Story:** As a maintainer, I want these two modules to arrive as additive schema and reused
components, so that a restart is safe and the existing test invariants keep holding.

#### Acceptance Criteria

1. THE Growth_OS SHALL deliver every schema change for this feature in new files in
   `growth_api/app/sql/` whose names match `^\d{3}_.+\.sql$` and whose numeric prefixes are
   greater than `015`.
2. THE Growth_OS SHALL make every statement in a new migration file a no-op on second
   application, because `migrate.run()` re-applies every file in full on every startup.
3. THE Growth_OS SHALL leave `001_schema.sql`, `002_affiliates_referrals_launch.sql`,
   `003_content_studio.sql` and `004_users_sessions_audit.sql` byte-identical.
4. THE Growth_OS SHALL declare `org_id BIGINT NOT NULL REFERENCES organisations(id)` on every
   table this feature adds.
5. THE Growth_OS SHALL leave `docker-compose.yml` declaring exactly the five existing services
   `postgres`, `growth-api`, `n8n`, `caddy` and `backup`.
6. THE Growth_OS SHALL add no package to `growth_api/requirements.txt`.
7. THE Growth_OS SHALL run every background task this feature needs as a Job_Queue handler
   registered through `jobs.handler` and reached by the existing `POST /jobs/run` tick, and SHALL
   add no scheduler and no worker process.
8. THE Growth_OS SHALL deliver every notification this feature needs through the
   Notification_Service using the existing categories `chat` and `marketplace`, and SHALL add no
   notification category.
9. THE Growth_OS SHALL store every binary object this feature needs through the Attachment_Store,
   with keys derived by the Attachment_Store and the existing extension allow-list, signature
   check and streaming size cap.
10. THE Growth_OS SHALL write every audit record this feature needs through `auth.audit` into
    `audit_log`.
11. THE Growth_OS SHALL read every organisation identifier this feature needs from
    `orgs.require_org()`.
12. THE Growth_OS SHALL list every configuration variable this feature adds in `.env.example`
    above the generated connector block marker, with an empty or clearly marked placeholder value.
13. THE Growth_OS SHALL leave `contacts`, `drafts`, `affiliates`, `payments` and the views in
    `010_views.sql` unchanged in schema and in scope.
14. THE Growth_OS SHALL make every multi-statement write this feature needs atomic, so that a
    failure part way through a status change, its history record and its notification leaves no
    partially applied change.

---

### Requirement 30: Server-rendered interface and operation without client script

**User Story:** As a team member on a locked-down browser, I want chat and the review screens to
work, so that a blocked script does not cost me the feature.

#### Acceptance Criteria

1. THE Growth_OS SHALL render every page this feature adds as server-generated HTML through the
   existing renderers in `growth_api/app/ui.py` and the per-module renderers, with no bundler, no
   package manifest and no client framework.
2. THE Growth_OS SHALL deliver every client-side behaviour this feature adds as an inline
   `<script>` block within the served HTML page.
3. WHILE client-side script does not execute, THE Chat_Service SHALL render the Messages present
   at page load and SHALL accept a Message, a reaction, a reply, an Attachment upload and every
   Group management action through a standard HTML form POST.
4. WHILE client-side script does not execute, THE Marketplace_Service SHALL accept every
   Reviewable_Field_Set edit, submission and decision through a standard HTML form POST.
5. THE Growth_OS SHALL HTML-escape every Message body, Group name, Group description, member
   display name, Attachment file name, Listing field value and decision note before writing that
   value into a response body.
6. THE Growth_OS SHALL render every page this feature adds inside the existing admin layout with
   the existing role-gated navigation, the signed-in user's name and role, and the sign-out
   control.
7. THE Growth_OS SHALL render every timestamp this feature displays in the timezone named by
   `DISPLAY_TZ`.
8. WHEN a rendered page shows a count, a status or an age, THE Growth_OS SHALL derive that value
   from the stored rows at request time rather than from a cached summary value.
