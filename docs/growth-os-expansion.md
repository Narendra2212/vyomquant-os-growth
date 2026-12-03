# Growth OS expansion: architecture assessment and implementation record

Scope: team task management, organisational group chat, AI content conversion and
multi-platform publishing, and strategy marketplace governance.

This document is the source of truth for what was decided, what was built, and what is not
built. Every feature carries an explicit status. Nothing here claims an external integration
works on the strength of a written API client.

---

## 1. Phase 0 — repository and architecture audit

### 1.1 The stack as it actually is

| Layer | What is there |
| --- | --- |
| API | FastAPI 0.115, one process, `growth_api/app/main.py` plus nine routers |
| Database | PostgreSQL 16, **raw SQL through psycopg 3**. No ORM, no query builder |
| Migrations | Numbered idempotent `.sql` files in `growth_api/app/sql/`, applied **in full on every startup** by `migrate.run()` under advisory lock 727274 |
| Frontend | **Server-rendered HTML built with f-strings** in `ui.py` / per-module renderers. No React, no bundler, no `package.json`, no JS build step. Small inline `<script>` blocks only |
| Auth | Cookie session (`sessions`, SHA-256 token hash), scrypt passwords, `auth.require_role(min_role)` FastAPI dependency, linear role ranks, same-origin check on every non-GET |
| Audit | `auth.audit(action, target, detail)` → `audit_log`, surfaced at `/admin/activity` |
| Navigation | Generated, not hardcoded: `nav.FIRST_PARTY` (first-party pages) + `registry.REGISTRY` (external products) |
| Scheduling | **n8n only**, external. `main.py`: "n8n schedules and triggers; this service holds the logic" |
| AI | xAI Grok API via `llm.py` (OpenAI-compatible endpoint, Responses API) |
| Deployment | One AWS Lightsail instance, `ap-south-1`, **2 GB RAM / 2 vCPU**, `docker-compose.lean.yml`, ~USD 12/month |
| Tests | pytest + hypothesis, 32 files, **requires a live PostgreSQL**, full run ≈ 27 minutes |

### 1.2 Repository invariants that constrain any change

`tests/test_repo_state.py` enforces these. They are not style preferences; breaking one fails
the suite.

1. `docker-compose.yml` declares **exactly five** services: `postgres`, `growth-api`, `n8n`,
   `caddy`, `backup`. A new service there is a test failure and a deliberate decision.
2. Every migration matches `^\d{3}_.+\.sql$` and contains `IF NOT EXISTS` or
   `CREATE OR REPLACE`. Every file re-executes on every boot, so every statement must be a
   no-op the second time.
3. `001`–`004` are **SHA-256 pinned**. They cannot be edited. Changes are additive files only.
4. The connector block of `.env.example` is generated from the registry
   (`scripts/sync_env_example.py --check` runs in the suite). New hand-maintained variables go
   **above** the generated marker.
5. The README product table is generated (`scripts/sync_readme_products.py --check`).

### 1.3 Blockers found — these change what "integrate with the existing system" can mean

#### B1. There is no multi-tenancy. Growth OS is one company's back office.

`users` has no organisation column. `contacts`, `drafts`, `affiliates`, `payments`,
`commissions`, `payouts` and every view are global. Growth OS is VyomQuant's own internal
growth system, not a system that hosts other companies' data.

Requirement section 7 asks for strict tenant isolation. Retrofitting `tenant_id` onto the
existing tables means touching `affiliates.py` (825 lines of money logic), `010_views.sql`
(264 lines of views), the commission uniqueness indexes, and the token-addressed creator
portal — the highest-risk code in the repository, for a capability the product does not
currently have a customer for.

**Decision taken:** every **new** table carries `org_id BIGINT NOT NULL REFERENCES
organisations(id)`, every new query filters on it, and an `organisations` row id 1
("VyomQuant") is seeded. Existing tables are untouched. This makes the new modules
tenant-isolated and the isolation testable, without a rewrite of the money core.

**Consequence to be explicit about:** this is *tenant-ready*, not *multi-tenant*. Until the
existing tables are migrated, Growth OS cannot host a second organisation, because a second
organisation's users would see the first organisation's contacts, drafts and revenue. Do not
describe the platform as multi-tenant on the strength of this change.

#### B2. There is no strategy marketplace in this repository.

`strategy` and `marketplace` appear in exactly two places in `growth_api/`, both inside an LLM
prompt string. There is no listing table, no submission route, no marketplace UI.

The marketplace belongs to the **VyomQuant trading SaaS**, a separate application. Growth OS
reaches it two ways, and both are one-directional:

- `SAAS_READONLY_DSN` — a **read-only** DSN (`fx.py`, `ingest.py` backfill).
- `POST /events` — HMAC-signed webhooks pushed *from* the SaaS *into* Growth OS.

Requirement 5 says "integrate the approval layer into the existing marketplace workflow" and
"do not create a separate external approval application". Both cannot hold here: the listing
rows live in another application's database that this one has no write path to.

**Open decision required from the product owner** (see §4). Nothing in Module Four is built
until it is answered, because every option implies a different data owner.

#### B3. There is no file storage, no object storage, and no media pipeline.

No `UploadFile` handler anywhere. No `boto3`, no S3 client, no FFmpeg, no `media` table.
`requirements.txt` is six lines.

#### B4. Video transcoding does not fit the current host.

The production instance is 2 GB RAM / 2 vCPU shared with PostgreSQL, n8n, Caddy, listmonk and
the API, with a 2 GB swap file absorbing spikes. One 1080p H.264 transcode will take both
vCPUs for minutes and can push the box into swap, which starves the API and n8n. Running
FFmpeg on this instance is not a configuration choice, it is an outage.

**Infrastructure decision required** (see §4). The media pipeline is written against a
storage and worker abstraction so the backend can be chosen without rewriting the module.

#### B5. There is no in-process background worker.

n8n is the only scheduler. Deadline warnings, transcodes, publish jobs and retries all need
durable, retryable work.

**Decision taken:** a `jobs` table in PostgreSQL claimed with `FOR UPDATE SKIP LOCKED`, driven
by a tick endpoint that n8n calls on a schedule. This follows the stated architecture (n8n
triggers, this service holds the logic) and adds **no** broker, no Redis, no Celery, and no
sixth Compose service.

#### B6. There is no real-time transport.

Server-rendered pages, no WebSocket, no SSE, no client framework. "Real-time messaging" on this
stack means Server-Sent Events, with PostgreSQL `LISTEN`/`NOTIFY` for cross-process fan-out if
the API is ever replicated.

#### B7. The test suite needs a database that this host did not have.

Docker is not installed. The native PostgreSQL 16 `bin/` directory is empty — the binaries are
gone, only the data directories remain. The WSL `Ubuntu-24.04` PostgreSQL 16 cluster works, on
port **5433**. `scripts/dev_test_db.sh` was added to start it and create the role and database:

```powershell
wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/<repo>/scripts/dev_test_db.sh
$env:GROWTH_DB_URL='postgresql://growth:growth@127.0.0.1:5433/vqtest'
.\.venv\Scripts\python.exe -m pytest -q
```

### 1.4 Overlap with existing functionality, and how it is reused rather than duplicated

| Requirement | Existing thing it integrates with |
| --- | --- |
| Approvals for content | `drafts` + `compliance.check()` + `/approvals` + `/admin/studio`. The publishing module **extends** this, it does not replace it |
| Audit records | `auth.audit()` → `audit_log`, shown at `/admin/activity` |
| Roles | `auth.ROLE_RANK` + `require_role`. Extended with one rank, not replaced |
| Navigation | `nav.FIRST_PARTY`. New pages are entries there; the sidebar needs no edit |
| Notifications by email | `mailer.send_email` |
| Scheduled work | n8n workflows in `n8n/workflows/`, loaded by `scripts/n8n-import.sh` |
| Content generation | `studio.py` + `llm.py` already generate per-platform text for 18 platforms. The publishing module consumes those drafts; it does not re-implement generation |

---

## 2. Decisions and assumptions recorded

| # | Decision | Why |
| --- | --- | --- |
| D1 | New tables are org-scoped; existing tables are not migrated | B1. Isolation where it is cheap and testable, no rewrite of the money core |
| D2 | One new role, `manager`, ranked between `editor` and `admin` | Requirement 7 names it. `ROLE_RANK` is compared relatively everywhere, so inserting a rank is safe |
| D3 | Task status `Overdue` is **derived**, never stored | A stored value needs a writer, and a writer that stamps `overdue` over `submitted_for_review` loses real state. `due_at < now()` is a predicate, and it is correct the instant the deadline passes with no job having run |
| D4 | `Assigned` and `Awaiting Acceptance` collapse into one status, `awaiting_acceptance` | Assignment is what creates the wait. Two statuses with one meaning drift apart |
| D5 | "Request clarification" is an update of kind `clarification`, not a status | The task has not changed hands or stalled; the assignee is still the holder. A status for it would need a second status to return from |
| D6 | Internal notification email bypasses the `drafts`/compliance pipeline | The compliance gate exists for outbound *marketing* to `contacts`. A task-assignment email is transactional. The sender resolves the address from `users.id` only and can never be handed an arbitrary address, which is what keeps the marketing path's guarantees intact. Email is **off by default** |
| D7 | Background work is a `jobs` table plus an n8n-driven tick endpoint | B5. No new broker, no sixth Compose service, matches the stated architecture |
| D8 | File storage is an abstraction with a local-disk backend by default | B3. Lets attachments work now and S3 be selected by environment later without touching callers |

---

## 3. Implementation status

Statuses used:

- **Done** — built, and its behaviour is asserted by a test that runs.
- **Schema only** — the migration is applied and verified; no application code reads it yet.
- **Code, untested here** — written and importable, but its effect needs a dependency or a
  credential this host does not have. Named individually, never counted as Done.
- **Blocked** — needs a decision or a credential.
- **Not started**.

### Phase 1 — core infrastructure

| Item | Status |
| --- | --- |
| `organisations` table, org 1 seeded, `users.org_id`, sequence corrected | Done |
| `manager` role, ranked between editor and admin | Done |
| `jobs` table: claim with `FOR UPDATE SKIP LOCKED`, exponential backoff, idempotency keys, lease reaping | Done |
| Job tick endpoint for n8n, `/admin/jobs` page with retry and cancel | Done |
| n8n workflow 16 "Background work", driving the queue and the deadline sweep every 15 minutes | Done |
| `notifications` with per-recipient de-duplication, preferences, inbox, mention parsing | Done |
| Notification email via the existing mailer, recipient resolved from `users.id` only | Done |
| `orgs.require_org()` — organisation read from the session, never from a parameter | Done |
| `db.tx()` / `tq` / `tone` — one transaction for a multi-row operation | Done |

Tests: `tests/test_jobs_notify.py`, 42 cases. Covers idempotent enqueue, claim exclusivity,
claim ordering, backoff growth and cap, attempt exhaustion, unregistered-kind failure, lease
reaping, tick ordering, a broken handler module not stopping the tick, per-person dedupe,
preference suppression, cross-user `mark_read` refusal, organisation-scoped inbox, and that a
hostile `email` key in a job payload cannot redirect a notification.

### Phase 2 — task management

| Item | Status |
| --- | --- |
| Schema: `tasks`, `task_assignees`, `task_updates`, `task_status_history`, `task_attachments`, `task_dependencies`, `task_deadline_alerts` | Done |
| `db.tx()` / `tq` / `tone` — a transaction for multi-row operations | Done |
| Creation: multi-assignee, priority, dates, estimate, category, instructions, deliverables, entity link | Done |
| Twelve-status state machine as a declarative table, with per-transition actor and reason rules | Done |
| Acceptance workflow: accept, decline with a mandatory reason, ask a clarifying question | Done |
| Progress updates, notes, blockers, review feedback, @mentions, append-only timeline | Done |
| Attachments: MIME allow-list, signature check, digest, organisation-scoped download | Done |
| Dependencies with cycle rejection (graph walked before insert, not a CHECK constraint) | Done |
| Deadline sweep at 48 h / 24 h / 6 h / due / overdue, de-duplicated, escalating on overdue only | Done |
| Admin controls: approve, request changes, reject, revoke, cancel, reassign, reschedule, reprioritise | Done |
| Self-review refusal, with the platform owner exempt | Done |
| My Tasks, Team Tasks, approval queue, workload, deadline calendar | Done |
| Filtering, search, sorting (whitelisted), pagination | Done |
| Audit record for every privileged action | Done |

Tests: `tests/test_tasks.py`, 128 cases. The transition matrix is tested both directly through
`check_transition` (the whole matrix, cheaply) and through `transition` (proving the handler
consults it rather than reimplementing the rule). Groups cover creation and field storage, who
may act, the mandatory-reason transitions, the full lifecycle, append-only history, attachments,
revocation preserving every note and file, reassignment keeping the previous holder, dependency
cycle rejection including a three-link chain and a diamond, the five deadline thresholds, tenant
isolation across nine operations, and listing with filters, search, sort and pagination.

Three bugs the tests found, all now fixed, recorded because each was invisible by inspection:

1. **`list_tasks` bound its parameters in the wrong order.** psycopg binds `%s` in the order
   they appear in the SQL *text*, and the overdue expression in the SELECT list carries one. The
   effect was not a binding error — `org_id` was silently handed to `status = ANY(...)`.
2. **The deadline dedupe key used a `%s` strftime code** for the epoch. That code is a platform
   extension and absent on Windows, where it raises "Invalid format string".
3. **A `%` typed into the task search matched every task.** The needle is a bound parameter so
   this was never a safety problem, but LIKE metacharacters are now escaped with `ESCAPE '\'`.

A fourth, repo-wide trap is now documented on `db.q`: because it passes a params tuple even when
the caller passed none, psycopg parses placeholders on every statement, so a literal percent in
SQL has to be written `%%`. This bites on `LIKE 'prefix%'`.

Two rules in that list are *not* in the requirement document and were added deliberately:

- **Self-review refusal.** A manager who is assigned a task cannot approve their own submission;
  the platform owner can, because the brief grants the owner recovery authority and a
  one-person organisation would otherwise have no way to close a task. Requirement 5.3 forbids
  self-approval for marketplace listings, and the same reasoning applies to a review whose whole
  purpose is a second pair of eyes.
- **Optimistic concurrency.** The status UPDATE carries `WHERE status = <the status read>`, so
  two managers approving the same submission produce one approval and one 409, rather than two
  history entries. Without it both callers pass `check_transition` and both write.

### Phase 3 — group communication

| Item | Status |
| --- | --- |
| Everything | Not started |

### Phase 4 — media and the video pipeline

| Item | Status |
| --- | --- |
| `storage.py`: derived keys, MIME allow-list with signature corroboration, streaming size cap, digest-on-write, local and S3 backends | Done |
| Schema: `media_assets`, `media_variants`, `video_projects`, `video_project_events` | Done |
| Pipeline structure: 9 stages, per-stage jobs, resume from last completed stage | Done |
| Compliance gate as a blocking pipeline stage | Done |
| Subtitle builder — proportional cue timing against real audio duration | Done |
| Chapter builder — derived from real runtime, YouTube's three-chapter and ten-second rules | Done |
| Capability probes for FFmpeg, edge-tts, Pexels, Anthropic, storage | Done |
| Research, script and SEO stages (Anthropic) | Code, untested here — no API credit on the key supplied |
| Voiceover stage (edge-tts) | Code, untested here — `edge-tts` is in `requirements-worker.txt`, not installed on this host |
| B-roll stage (Pexels) | Code, untested here — needs a Pexels key |
| Render stage (FFmpeg) | Code, untested here — FFmpeg is deliberately absent from the API host |
| Media upload: multi-file, streaming size cap, per-file failure isolation, duplicate reporting | Done |
| Media library and asset detail pages, original and variant download | Done |
| `PLATFORM_SPECS` — declarative per-platform limits and rendition sets for five destinations | Done |
| Variant planner: per-destination decisions, impossible destinations reported with the rule | Done |
| `media_probe` / `media_plan` / `media_build_variant` job handlers | Done (handlers tested; FFmpeg paths untested here) |

Tests: `tests/test_media.py`, 78 cases. The planner is pure, so most of it needs no database.

**The planner's central decision.** An eleven-minute source cannot become a 90-second Reel.
There were three options and only one is honest:

1. Truncate silently. The reviewer then approves "a Reel" that is the first 90 seconds of
   something else, having been shown a thumbnail. This is how a published post nobody intended
   gets made, so it is not offered.
2. Mark it `failed`. But `failed` means "a retry might work", and the dashboard offers a retry
   button for it. No retry will make the source shorter.
3. Mark it `skipped`, with the platform's own rule in words.

The planner does (3), and a test asserts the refusal quotes both durations and says what to do
instead. `Rendition.trim_allowed` exists so a destination where cutting *is* the normal
editorial choice can opt in explicitly, per rendition — a test asserts nothing in the table
currently has, so truncation cannot happen by accident.

**On the numbers in `PLATFORM_SPECS`.** They are configuration, not facts the application knows.
Every platform changes its limits. The table cites what each entry is, the planner reads the
table rather than hard-coding comparisons, and the upload page says so to the operator. Verify
against current platform documentation before trusting a refusal, and treat a surprising refusal
as a stale table rather than a bad source.

One bug the tests found: an absent FFmpeg raised *before* the `try` that records a failure, so
the variant sat at `planned` with no explanation. The status was right — nothing was attempted,
and the job's retry succeeds once it lands on the worker — so the fix records the reason in
`note` and leaves the status truthful, rather than marking it `failed` and offering a retry
button for something no retry on that host can fix.

Tests: `tests/test_video_pipeline.py`, 54 cases. Covers pipeline wiring (every runnable stage
has a handler; compliance precedes voiceover and render; review is the penultimate stage),
subtitle monotonicity and duration coverage, timestamp formatting including the
rounding-to-a-whole-second carry, chapter validity rules, path-traversal resistance across seven
hostile filenames, extension/signature agreement including the mp4 offset case, and that no
credential is hardcoded in the module.

**What is honestly not proven:** no video has been produced. The four stages that need an
external dependency have never executed. That is a statement about this host, not about the
code, and it is exactly the distinction section 13 of the brief asks for.

### Phase 5 — centralised publishing and social integration

| Item | Status |
| --- | --- |
| Schema: `social_accounts`, `social_content_items`, `social_platform_targets`, `social_approvals` | Done |
| Organisation publishing policy: `auto_publish_enabled`, `require_second_reviewer`, both off by default, admin-only page, audited | Done |
| Approval dashboard: queue, per-destination cards, per-platform previews and character counts | Done |
| Per-platform metadata editor, with the platform's own limit enforced | Done |
| Individual approval **and** bulk approval, recorded as distinguishable decisions | Done |
| Compliance gate as a hard precondition of approval | Done |
| Append-only approval history | Done |
| Scheduling, cancellation, retry, and the per-destination publish gate | Done |
| Internal-versus-native draft indicator | Done |
| Partial-publication rollup, derived from the destination rows | Done |
| YouTube, Instagram, Reddit, X, Telegram connectors | **Not implemented.** `CONNECTORS` is empty and a test asserts it stays that way |

Tests: `tests/test_publishing.py`, 92 cases.

**The gate is the product.** Connectors can arrive later; a review step that can be bypassed is
worse than none, because it produces the paperwork of approval without the fact of it. Four rules
are enforced rather than trusted, each asserted from several angles:

1. **Nothing publishes without an approval row.** `status = ANY(PUBLISHABLE)` is in the WHERE
   clause of the claiming UPDATE in `publish_target`, and `PUBLISHABLE` is exactly
   `{approved, scheduled}` — pinned by a test, because widening it is the one edit that could let
   unreviewed content out. A parametrised test walks all eight other statuses and asserts none
   can publish. Scheduling and retry both route through the same gate rather than around it.
2. **A blocking compliance finding makes approval impossible.** The gate runs at creation and
   again at approval, because the body can be edited in between and a gate that runs once is a
   gate on the first draft.
3. **An internal draft is never labelled a native platform draft.** `draft_kind` defaults to
   `internal`, so the misrepresentation requires someone to write code to cause it.
4. **Automatic publishing is off unless an administrator enabled it.** A missing organisation row
   falls back to the *strictest* policy, so an unresolved organisation can never be the reason
   content went out unreviewed.

Two consequences worth calling out, both tested:

- **Editing an approved destination withdraws its approval.** The approval was of particular
  words; keeping it after they changed would make the approval record false.
- **Cancelling leaves a published destination alone.** Un-publishing needs the platform's delete
  API, which is a different and irreversible operation from "do not publish this". Putting both
  behind one button is how a live post gets deleted by someone who meant to stop a schedule.

A connector that cannot confirm a post is a failure, not a success: `publish_target` requires an
`external_post_id` from the platform before it writes `published`. Requirement 4.9, and the
reason the dashboard cannot claim a post that does not exist.

Every platform still needs a developer application created under VyomQuant's own accounts. None
of those credentials are in this repository and none can be created from here.

### Phase 6 — strategy marketplace governance

| Item | Status |
| --- | --- |
| Everything | Blocked on B2 — the listing data has no owner in this repository |

---

## 4. Decisions needed from the product owner

These are not clarifications of wording. Each one changes the data owner or the cost of the
system, and guessing wrong means building the wrong thing.

1. **Multi-tenancy (B1).** Will Growth OS host other companies, or is it VyomQuant's own back
   office? If other companies, the existing money tables need an org migration, which is its
   own project with its own reconciliation plan.
2. **Marketplace ownership (B2).** Three options:
   - (a) Growth OS owns submission and approval; approved listings are **pushed** to the SaaS
     through a new authenticated write API that the SaaS team builds. Needs that API.
   - (b) The SaaS owns the listings; Growth OS gets a write-capable DSN or API and mutates an
     approval column there. Needs credentials and a schema contract.
   - (c) The approval workflow is built in the SaaS instead. Then it is out of scope here.
3. **Media budget (B4).** Transcoding needs either a separate worker instance (roughly a
   USD 20–40/month Lightsail box with 4 GB RAM) or AWS Elemental MediaConvert (per-minute
   billing, no instance to run). Plus S3 for originals and variants. The current total spend is
   USD 12.10/month, so this is a material change.
4. **Social platform credentials.** Each platform needs a developer application created and
   reviewed under VyomQuant's own accounts. Instagram publishing additionally requires a
   Business or Creator account connected to a Facebook Page and a reviewed Meta app. These
   cannot be created from here.

---

## 4a. The RichFounder notebook: what was adopted and what was not

The video pipeline was adapted from a supplied Colab notebook. Its seven-stage sequence is
sound and is kept. These are the changes, and why each one is not optional.

**Security, before anything else.** The notebook carried a live Anthropic key and a live Pexels
key in a committed cell. Both must be treated as compromised and rotated. Neither was copied
into this repository, and `tests/test_video_pipeline.py::TestNoHardcodedCredentials` asserts
that the module that replaced the notebook reads every credential from the environment and
contains neither leaked string.

| Notebook | Here | Why |
| --- | --- | --- |
| `time.sleep(60)` before each of four model calls | Each stage is a queued job; `VIDEO_STAGE_PACING_SECONDS` defaults to **0** | Four minutes of blocked execution regardless of whether the limit was near. A real rate-limit response now fails the job and `jobs.fail` reschedules it with exponential backoff, so the wait matches the actual limit |
| Seven stages in one cell | Nine persisted stages, resumable from `video_projects.stage` | A failed render discarded the research, the verified facts and the script — all of it paid for. Recovery meant buying them again |
| `MIN_QUALITY_SCORE` with `hook_score = 9 if word_count > 1200 else 7` | Removed. The structural checks survive as hard gates: a script under 400 words blocks, research with no beats blocks | A word count is not a hook score. Reporting it as `8.5/10` invents precision that does not exist |
| Prompts asking for "shocking facts with specific dollar amounts", a `$20+` CPM target, two affiliate placements, a viral probability | Prompts grounded in `product_facts.json`; `llm.BRAND_BRIEF` forbids profit, return and win-rate claims | RichFounder is a get-rich channel. VyomQuant markets an algorithmic crypto product in India under ASCI rules, and `growth-os.md` forbids those claims outright. A prompt that solicits them produces a script the compliance stage blocks two stages later, having already been paid for |
| No compliance step | `compliance` is a stage, and a blocking finding stops the pipeline at `status='blocked'` | Nothing is rendered or uploaded while a blocking finding stands. The stage stores the full `compliance.check()` result, so a reviewer sees the rule that fired and the text that fired it |
| `moviepy==1.0.3` plus ImageMagick, with its policy file patched by `sed` | FFmpeg called directly | `moviepy.editor` no longer exists in 2.x, and `TextClip` needs ImageMagick. Two dependencies removed |
| `TextClip` overlays timed at `dur_main / (len(text_overlays) + 1)` | An SRT track timed proportionally against the real audio duration | The notebook's timing is unrelated to what is being said. An SRT is also a deliverable every platform accepts, and needs no ImageMagick |
| `asyncio.get_event_loop().run_until_complete(...)` | `asyncio.run` on a dedicated thread | The notebook form raises `RuntimeError` when a loop is already running, which is always true inside FastAPI |
| `except:` around every clip, text and card | Named exceptions, with the failure recorded | `safe_txt` returning a 4×4 colour clip on failure produces a video with silently missing text. A bare `except` on the render hides a broken font the same way |
| Fixed chapters `0:00 / 1:30 / 3:00 / ...` | Chapters derived from the rendered duration | The fixed list overruns any video shorter than ten minutes, and YouTube rejects a chapter past the runtime |
| `token.pickle` holding OAuth credentials | Not carried over. See §6 | Unpickling executes arbitrary code in the pickle, and the file is an unencrypted refresh token on disk |
| Pillow/Unsplash composed thumbnail, uploaded | A frame extract offered to the reviewer | Generating a branded image nobody approved and uploading it is the opposite of an approval workflow. Requirement 4.5 gives the reviewer a thumbnail field |
| `files.download(...)` | Assets stored through `storage.py` | Colab-only |
| Four pillars: startup, trading, investing, automation | The seven keys of `llm.ANGLES` | Those four are RichFounder's remit. Reusing the existing angle vocabulary means a video and a text post on the same topic are constrained identically — and a test asserts the pillar keys are a subset of `llm.ANGLES` |

### Where the pipeline runs

Not on the API host. The render, voiceover and b-roll stages need FFmpeg and `edge-tts`, which
are in `growth_api/requirements-worker.txt` and deliberately not in `requirements.txt` —
`docs/growth-os-expansion.md` blocker B4. `video.capabilities()` reports what a host is missing,
and the render stage blocks with a message naming the worker host rather than failing obscurely.

---

## 5. Known limitations

- Tenant isolation covers the new tables only. See B1.
- Row-level security is not in place anywhere, including the new tables: `growth-api` connects
  as the cluster superuser, which bypasses RLS unconditionally. The README records this as a
  pre-existing upgrade path. New-table isolation is enforced in the query layer, exactly as the
  creator portal's `ScopedAccessor` does.
- Deadline warnings fire when the job tick runs. With the recommended 15-minute n8n schedule a
  warning lands within 15 minutes of its threshold, not at the second.
- Attachments and media are stored on the local filesystem by default. On the single Lightsail
  instance that directory is **not** backed up by `scripts/pg-backup.sh`, which dumps PostgreSQL
  only. Either set `MEDIA_BACKEND=s3` or add the media directory to the backup script before
  relying on it.
- **Workflow 16 is generated but not active.** `scripts/n8n-import.sh` imports everything
  inactive on purpose, because activating a schedule trigger starts firing real jobs. Until it
  is activated in the n8n UI, jobs accumulate in `queued` and no deadline warning, notification
  email, media conversion or pipeline stage ever runs. It is the one workflow whose absence is
  silent, so activate it first.
- The test suite is slow against a WSL PostgreSQL on this host: roughly 50 ms per connection,
  and `db.q` opens one per statement by design. That is an environment cost, not a code cost —
  the same suite against a local socket is an order of magnitude faster.
- The pipeline's four externally dependent stages have never executed. See the status table.
- `jobs.register_handlers()` uses `importlib.import_module`, which returns a cached module. A
  handler registry emptied at runtime would not refill. Nothing empties it in production; the
  consequence is that the recovery path is untested because it is unreachable.

---

## 6. Next increment, in order

1. **Activate workflow 16** in the n8n UI, and run `scripts/n8n-import.sh` first if it has not
   been imported. One click, and nothing asynchronous works without it.
2. **The worker host.** `Dockerfile.worker` and `docker-compose.worker.yml`, on a separately
   sized instance, so the four untested stages can be run for real. This is where the pipeline
   stops being code and starts being a video. Needs decision 3 in §4.
3. **YouTube private upload.** The connector, then the approval-gated visibility change.
   Requires, and will be built in this order:
   - A Google Cloud project with YouTube Data API v3 enabled.
   - An OAuth client (Desktop or Web) and consent-screen configuration. Publishing to a channel
     the application does not own needs Google verification, which takes weeks.
   - `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`, `YOUTUBE_OAUTH_REDIRECT_URI`,
     and `SOCIAL_TOKEN_KEY` (a Fernet key for encrypting the stored refresh token).
   - A `social_accounts` table holding the encrypted refresh token, never a `token.pickle`.
   - Upload with `status.privacyStatus = 'private'`, store the returned video id, and change
     visibility **only** after approval — with the upload keyed on an idempotency key so a
     retried job cannot produce a second video.
   Note the quota: an upload costs 1,600 units against a default daily quota of 10,000, so six
   uploads a day without a quota increase request.
4. **Group chat**, then **the marketplace approval layer** once decision 2 in §4 is answered.
