# Handoff: Growth OS chat and marketplace

Written at commit `19ecd1d`, which is level with `origin/main`. Everything described here is
committed and pushed; the working tree was clean when this was written. A new machine needs a
clone, a PostgreSQL, and the `.env` values transferred out of band.

This document is the durable reference. The prompt that starts work on a new machine points here.

---

## 1. What this repository is

VyomQuant Growth OS: the business-automation system for VyomQuant, an algorithmic crypto trading
SaaS. Creator discovery and outreach, a creator revenue-share programme, a user referral programme,
lifecycle email, multi-platform content, launch tracking, partnerships.

Architecture, unchanged by this work: **n8n schedules and triggers, growth-api holds the logic,
PostgreSQL stores it.** Claude drafts and scores. Every outbound message passes
`compliance.check()` and human approval.

- FastAPI 0.115, psycopg 3, **raw SQL, no ORM**, PostgreSQL 16.
- Frontend is **server-rendered HTML built from Python f-strings** via `ui.admin_page`. No React,
  no bundler, no `package.json`, no build step. Inline `<script>` only.
- Production is one AWS Lightsail instance in `ap-south-1`, 2 GB / 2 vCPU, serving
  `growth.vyomquant.in`, about USD 12/month. See the README's live-deployment section.

Read before writing any code:

1. `.kiro/steering/growth-os.md` — the non-negotiable project rules.
2. `README.md` — the deployment, the scheduled work, and what is deliberately not automated.
3. `docs/growth-os-expansion.md` — the status matrix, the architectural decisions, the blockers.

---

## 2. State at handoff

### Shipped earlier in the expansion, with tests

| Module | File | Tests |
| --- | --- | --- |
| Organisation scoping, `manager` role | `app/orgs.py`, `sql/012` | via the module suites |
| Durable job queue | `app/jobs.py` | `tests/test_jobs_notify.py` |
| Notifications | `app/notify.py` | `tests/test_jobs_notify.py` |
| Binary storage | `app/storage.py` | `tests/test_video_pipeline.py` |
| Task management | `app/tasks.py`, `sql/013` | `tests/test_tasks.py` |
| Media library and variant planner | `app/media.py`, `sql/014` | `tests/test_media.py` |
| Video pipeline | `app/video.py` | `tests/test_video_pipeline.py` |
| Centralised publishing approval | `app/publishing.py`, `sql/015` | `tests/test_publishing.py` |

Those five test files passed together with the pre-existing suite at the last full run on the
origin machine. Re-establish that baseline on the new machine before writing anything new — see
section 4.

### The in-flight feature

Spec: `.kiro/specs/growth-os-chat-and-marketplace/` — `requirements.md` (30 EARS requirements),
`design.md` (full DDL, 32 correctness properties, a retry-versus-terminal error table),
`tasks.md` (26 tasks, 133 items), `amendments.md` (three records), `tasks.meta.json` (progress).

**Complete: tasks 1, 2 and 3.** Ten items.

- Task 1 — the three requirement amendments, recorded in `amendments.md` rather than by editing
  `requirements.md`. Each quotes its amended site as-written and as-amended so it can be folded
  back verbatim, names its downstream code carrier, and states what to do if refused.
- Task 2 — `sql/016_chat.sql`: 10 tables, 25 indexes, 23 constraints. Applied four times; passes
  2 onward emit only `NOTICE ... skipping`. `scripts/check_migrations.py` now *exercises* 11
  constraints and asserts the name of the rejecting one.
- Task 3 — `app/chat.py`, 969 lines: the 24-row declarative permission table, `capabilities_of`,
  `check_group_action` implementing the fixed refusal order, `available_group_actions` derived
  from it, and the body-masking pair.

**Remaining: tasks 4 to 26.** 123 items, of which about 50 are non-optional leaves. The next
ready task is **4.1**. The chat graph is serial from here, so there is little to parallelise.

---

## 3. Transferring to the new machine

```bash
git clone https://github.com/Narendra2212/vyomquant-os-growth.git
cd vyomquant-os-growth
git log --oneline -1          # expect 19ecd1d or later
python -m venv .venv
.venv/Scripts/pip install -r growth_api/requirements.txt pytest httpx hypothesis
```

`pytest`, `httpx` and `hypothesis` stay off `growth_api/requirements.txt` deliberately — the
Dockerfile installs that file into the runtime image.

**Two things the clone will not bring.**

**`.env` is gitignored and must move out of band.** Never through git, a chat window, a ticket or
email. The production values live in AWS SSM Parameter Store under `/vyomquant-growth/<KEY>` as
`SecureString`; pull them there rather than copying a file. For local work, copy `.env.example`
and fill in only what you need — most of it can stay empty.

**The 17 vendored product trees are gitignored.** They are not needed for this feature. The
README's product table records the pinned version of each if you need one back.

### Still-unrotated credentials

A notebook pasted into the origin session carried a live Anthropic key and a live Pexels key in
plaintext. Both must be treated as compromised. **Rotate them before the new machine runs anything
that reads them**, and confirm rotation rather than assuming it happened:

- Anthropic: console.anthropic.com -> API Keys -> revoke and reissue.
- Pexels: pexels.com/api -> regenerate.

Neither key is in the repository. `tests/test_video_pipeline.py::TestNoHardcodedCredentials`
asserts the module that replaced that notebook contains neither string.

---

## 4. Getting tests running, and the traps

The suite needs a live PostgreSQL 16. Any of these works; pick whichever the new machine has.

```bash
# Docker, if present -- simplest
docker run -d --rm --name vqpg -e POSTGRES_USER=growth -e POSTGRES_PASSWORD=growth \
  -e POSTGRES_DB=vqtest -p 5433:5432 postgres:16
export GROWTH_DB_URL=postgresql://growth:growth@127.0.0.1:5433/vqtest
```

```powershell
# WSL, which is what the origin machine had to use
wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/<repo>/scripts/dev_test_db.sh
# use the address the script PRINTS, not 127.0.0.1
$env:GROWTH_DB_URL='postgresql://growth:growth@<printed-address>:5433/vqtest'
```

Tables are created by the tests, which call `migrate.run()`.

Baseline before writing anything:

```powershell
.venv/Scripts/python -m pytest tests/ -q --no-header -p no:cacheprovider
python scripts/check_migrations.py      # applies every migration twice, exercises 11 constraints
```

### Environment traps the origin machine hit

- **Use the printed WSL address, never 127.0.0.1.** The WSL2 localhost relay fails intermittently
  as "server closed the connection unexpectedly" or a connect timeout, with the cluster healthy
  inside WSL. Docker on a normal host does not have this problem.
- **WSL shuts the VM down when idle, killing the cluster mid-run.** Hold it open in another
  terminal: `wsl -d Ubuntu-24.04 -u root -- bash -c "while true; do sleep 60; done"`.
- **The suite is slow against a WSL database:** roughly 50 ms per connection, and `db.q` opens
  one per statement by design, so a 120-case file takes 8 to 15 minutes and the full suite about
  27. On a local socket it is an order of magnitude faster. Prefer the narrowest relevant file.
- `TestPendingDeletions.test_no_bak_files_remain` in `tests/test_repo_state.py` rglobs the whole
  repository including `.venv` and the vendored trees. Select
  `tests/test_repo_state.py::TestDeploymentBoundary` when you only need the invariants.

### Code traps, each a real bug found by a test

- **A literal percent in SQL must be written `%%`.** `db.q` passes a params tuple even when the
  caller passed none, so psycopg parses placeholders on every statement. This bites on
  `LIKE 'prefix%'`. Documented on `db.q`.
- **psycopg binds `%s` in SQL *text* order.** A placeholder inside a SELECT expression comes
  before the WHERE clause parameters. Getting it wrong does not raise — it silently binds the
  wrong value. This is how `list_tasks` shipped broken.
- **`%s` as a strftime code is a platform extension, absent on Windows.** Use
  `int(dt.timestamp())`.
- **Do not mix the process clock and the database clock.** `chat._elapsed_s` defaults to the
  process clock while `created_at` comes from PostgreSQL. On the origin machine the database ran
  a year ahead of the host, which made every elapsed time negative and every author edit window
  look open. The writes must pass the database clock. Verify tasks 5 and 6 actually do.

---

## 5. Rules that are not negotiable

From `.kiro/steering/growth-os.md`, and all of them have a test behind them:

- Every admin page and form handler takes a role dependency. Never weaken password hashing,
  throttling or the same-origin check.
- **Never bypass or weaken `compliance.check()` or the approval step.**
- **Never add a profit, return or win-rate claim anywhere.** Never add a claim about VyomQuant
  that is not in `growth_api/app/data/product_facts.json`.
- Money logic changes need new or updated tests covering refunds and duplicates.
- Never print, log, echo or commit a secret, and never read an SSM `SecureString` back into
  terminal output.
- Schema changes go in a new numbered idempotent file in `growth_api/app/sql/`. Never edit an
  applied file's meaning. `migrate.run()` re-executes every file on every startup.

Repository invariants enforced by `tests/test_repo_state.py`:

- `docker-compose.yml` declares **exactly five** services. A sixth fails the suite.
- Every migration matches `^\d{3}_.+\.sql$` and contains `IF NOT EXISTS` or `CREATE OR REPLACE`.
- `001` to `004` are SHA-256 pinned and must not be edited.
- `.env.example`'s connector block is generated from the registry. Hand-maintained variables go
  **above** the generated marker.

Feature-specific, from the spec:

- **R29.6 forbids adding any package to `growth_api/requirements.txt`.** Outbound HTTP uses
  `urllib`, as `integrations.py` does.
- **NG1: no social platform connector, in any form.** `publishing.CONNECTORS` stays empty and
  `marketplace.PUBLICATION_INTERFACE` is created empty, each with a test asserting it stays that
  way. A connector present but untested would publish on unverified code.
- Chat transport is **incremental polling at a 1 to 2 second interval**. Server-Sent Events and
  any held-open per-viewer stream are ruled out: `db.q` has no pooled or held connection, and one
  uvicorn worker on a 2 GB host cannot hold 25 request slots open. R10.9 makes this observable —
  zero Growth OS PostgreSQL connections between polls.

---

## 6. How to resume the task loop

The next ready task is **4.1**. For each task:

1. `task_list` with `status: "ready"` to get the next dispatchable task.
2. `task_update` to `in_progress`, and wait for the result.
3. Dispatch to the `spec-task-execution` sub-agent in a **separate** response, with the task id
   and `tasks.md` path. Give it the environment facts from section 4 — especially the database
   address and the traps — because a sub-agent that rediscovers them wastes a run.
4. On success, `task_update` to `completed`. A parent completes automatically when its children do.

Each task should leave the application importable and its own test file passing. Verify with the
narrowest relevant file, not the whole suite.

### What the sub-agents kept getting right, and worth preserving

Three of the first seven tasks found a real defect, every time because the executor verified a
claim instead of accepting it: the migration executor applied the DDL four times with a notice
handler attached rather than trusting "it is idempotent"; the checker executor deliberately broke
its own probes to confirm all three failure paths report; the rule-core executor's own run caught
the clock mixing. Ask for that, and treat "I verified X by doing Y" as the deliverable rather than
"X is done".

Also preserve the habit of **escalating rather than deciding unilaterally**. Task 3.1 found that
`GROUP_ACTIONS` had no `leave` row and stopped to ask instead of inventing one. The answer was to
add it, because the declarative table exists to be the single place authorisation is answered —
but a sub-agent guessing either way would have been worse than the question.

---

## 7. Decisions the product owner still owes

These are not clarifications. Each changes what is worth building.

1. **Marketplace ownership — blocks tasks 13 to 22.** `docs/growth-os-expansion.md` §4 decision 2.
   The spec assumes option (a): Growth OS owns submission and approval, and pushes approved
   listings to the SaaS through an API their team builds. Under (b) the SaaS owns the rows and
   only the publication interface changes. Under (c) tasks 13 to 22 are dropped whole. **Asked four
   times on the origin machine and never answered. Do not build the marketplace until it is.**
2. **`CREATE EXTENSION IF NOT EXISTS pg_trgm` is not privilege-guarded** in `016_chat.sql`. The
   design's `pg_extension` guard protects the trigram *index* creation, not the extension
   statement. It works today because `growth-api` connects as the cluster superuser. On a managed
   PostgreSQL where that role cannot create extensions, **boot would hard-fail**, because
   `migrate.run()` executes every file on every startup. Cheapest to settle before `017` lands.
3. **Activate n8n workflow 16.** `scripts/n8n-import.sh` imports workflows inactive on purpose,
   because activating a schedule trigger starts firing real jobs. Until 16 is active, jobs
   accumulate in `queued` and no deadline warning, notification email, media conversion or
   pipeline stage runs. It is the one workflow whose absence is silent.
4. **A worker host for the media pipeline.** Six pipeline stages (research, script, SEO,
   voiceover, b-roll, render) have never executed — no Anthropic credit, no Pexels key, no FFmpeg.
   Transcoding cannot run on the 2 GB production instance; it needs a separate worker or
   MediaConvert, plus S3. `growth_api/requirements-worker.txt` and `video.capabilities()` exist
   for this.
5. **Platform developer applications** for YouTube, Instagram, Reddit, X and Telegram, if the
   connectors are ever to be built. Instagram additionally needs a reviewed Meta app tied to a
   Business account.

---

## 8. Deployment: do not do it unprompted

`scripts/aws_deploy.sh` runs `terraform apply -input=false -auto-approve` against live AWS and
then deploys over SSM. The README warns about exactly this. Deploying affects a public service.

The origin machine could not deploy at all: Terraform was not installed. Whether the new machine
can is beside the point — **get explicit authorisation naming the environment first.**

The lower-risk path the README documents, for a code-only change:

```bash
ssh -i ~/.ssh/vq-growth-key.pem ubuntu@16.4.71.123
cd /srv/vq/app
GIT_SSH_COMMAND="ssh -i ~/.ssh/gh_deploy -o IdentitiesOnly=yes" git pull
docker compose -f docker-compose.lean.yml up -d --build
```

Before any deploy: `migrate.run()` applies `016_chat.sql` on the next start. It has been verified
idempotent four times over on a copy of 001 to 015, but it has never run against production data.
Take a backup first — `scripts/pg-backup.sh`, then `scripts/upload-backup.sh`.

Note also that the media directory is **not** covered by `pg-backup.sh`, which dumps PostgreSQL
only. Either set `MEDIA_BACKEND=s3` or add the directory to the backup script before relying on
local attachment storage.
