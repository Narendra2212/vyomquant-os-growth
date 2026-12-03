# Unified Social Publishing — Tasks

Status vocabulary, used strictly:

- **done** — implemented and covered by automated tests that pass.
- **done, unverified against the live platform** — implemented and tested against mocked
  responses; no credential exists in this repository and no real post has been made.
- **not started** — no code.
- **blocked** — cannot proceed, with the blocker named.

## Stage 1 — Foundation

- [x] **1.1 Audit the existing publishing path.** `done`. Found `015_publishing.sql`
  (`social_accounts`, `social_content_items`, `social_platform_targets`, `social_approvals`,
  organisation policy columns), `publishing.py` (gate, compliance, scheduling, retry, rollup,
  partial-publish preservation, audit trail), `connectors.py` (Telegram, Reddit, X adapters,
  untracked and never wired into startup), `jobs.py` (durable queue, idempotency keys, backoff),
  `media.PLATFORM_SPECS` (per-platform limits). Most of what the brief proposed building already
  existed.
- [x] **1.2 Audit the reference implementations and their licences.** `done`. Postiz is
  **AGPL-3.0** (`postiz-app-main/LICENSE`, verified). Decision: do **not** read or adapt its
  provider source into this proprietary codebase; implement from each platform's official
  documentation instead. Post4U is MIT and would be adaptable with attribution, but its
  PRAW-based Reddit approach is explicitly not the production strategy, so nothing was taken.
- [x] **1.3 Migration 023.** `done`. `social_destinations`, `social_platform_post_data`,
  `social_account_health`; `destination_id` on targets; identity columns on accounts; the index
  swap. Verified additive and idempotent — `check_migrations.py` reports 23 files applied and
  re-applied with no error.
- [x] **1.4 Replace the platform-only uniqueness.** `done`. `UNIQUE (item_id, platform)` →
  `UNIQUE (item_id, platform, COALESCE(destination_id, 0))`. Required editing `015_publishing.sql`
  so a re-run cannot recreate the dropped index and crash startup; documented in both files and in
  design §3.
- [x] **1.5 Fix `create_item`'s conflict target.** `done`. `ON CONFLICT` infers an index by
  definition and cannot match an expression index by column list.
- [x] **1.6 Credential encryption.** `done`. `crypto.py`: Fernet, `v1:` scheme marker, two-key
  rotation window, refusal rather than plaintext fallback, ciphertext fingerprint for the UI.
  `cryptography` moved into the API image.
- [x] **1.7 Register secrets for redaction.** `done`. Both keys plus the Reddit, X and Discord
  secrets added to `safe.FIRST_PARTY_SECRET_ENVS`; public client ids deliberately excluded.
- [x] **1.8 Wire provider registration into startup.** `done`. `connectors.register()` had no
  caller anywhere; it and `social.register()` now run in the FastAPI lifespan after
  `migrate.run()`.

## Stage 2 — Destination model

- [x] **2.1 Destination CRUD with organisation scoping.** `done`. The account is re-read under the
  caller's `org_id` before a destination is attached; cross-organisation reads return `None`.
- [x] **2.2 Encrypted per-destination secrets.** `done`. Verified by reading the column back raw.
  With no key, creation is refused and no row appears.
- [x] **2.3 Reconnect semantics.** `done`. Keeps the stored secret when none is supplied, and
  returns the destination to `unverified` because the place may be the same but the permission is
  not known to be.
- [x] **2.4 Community rules storage.** `done`. Rules URL, allowed content types, frequency,
  promotional permission, moderator-approval flag, guidelines, last reviewed.
- [x] **2.5 Named-person posting confirmation.** `done`. Stored as who-and-when.
- [x] **2.6 The destination gates.** `done`. Verified status, confirmation, promotional
  permission, frequency window — each returning a sentence rather than a boolean.
- [x] **2.7 Anti-spam gates.** `done`. Duplicate-to-same-community and mass-cross-posting, exact
  match on the normalised body, scoped per organisation.
- [x] **2.8 Account health history.** `done`. Append-only, written on every verification.

## Stage 3 — Discord

- [x] **3.1 Webhook mode.** `done, unverified against the live platform`. `?wait=true` so a
  publication can be confirmed; per-message display name and avatar from destination metadata.
- [x] **3.2 Bot mode.** `done, unverified against the live platform`. REST only; no gateway, no
  privileged intents.
- [x] **3.3 Explicit mode matching.** `done`. A destination on the generic `api` default is
  reported as misconfigured rather than silently treated as bot mode.
- [x] **3.4 Verification.** `done, unverified against the live platform`. Webhook GET resolves the
  channel and guild; bot mode distinguishes a permission refusal from a credential refusal.
- [x] **3.5 Media attachments.** `done`. Discord's documented `payload_json` + `files[n]`
  multipart, with a configurable boost-tier ceiling.
- [x] **3.6 Rate-limit handling.** `done`. Body `retry_after`, header fallback, floor of 1s,
  ceiling of 900s, carried on a `ConnectorError` subclass.
- [x] **3.7 Permanent/transient split.** `done`. Shaping failures return; call failures raise.
- [x] **3.8 Platform spec.** `done`. `media.PLATFORM_SPECS["discord"]` with the 2,000-character
  limit and attachment renditions.

## Stage 4 — Tests

- [x] **4.1 Encryption tests.** `done`. Round trip, non-determinism, tamper rejection, missing
  key, malformed key without echoing it, cross-key unreadability, rotation window, row rotation,
  fingerprint stability and key-independence.
- [x] **4.2 Schema tests.** `done`. Old index absent, new index present, new tables present, one
  item to two destinations permitted, the same destination twice refused, two destinationless
  targets on one platform still refused (the `COALESCE` property).
- [x] **4.3 Destination tests.** `done`. Encryption at rest, refusal without a key, organisation
  isolation on read/list/confirm, platform mismatch, empty identifier, reconnect semantics.
- [x] **4.4 Gate tests.** `done`. Each of the four destination gates and both anti-spam rules.
- [x] **4.5 Discord tests.** `done`. `wait=true`, URL construction, content shaping, embeds,
  display name, bot endpoint and header, missing token, generic mode, over-limit refusal, empty
  post, no-message-id confirmation failure, multipart shape, oversized attachment, four error
  codes, unreachable host, non-JSON reply, unreadable stored credential, four rate-limit cases.
- [x] **4.6 Gate-integrity tests.** `done`. An unapproved target is refused by the gate with no
  HTTP call made; an approved one publishes; a second publish does not post again; a failure on
  one destination leaves a sibling published.
- [x] **4.7 Repair the WSL test environment.** `done`. A VHD fault had left the venv's `openai`
  package unreadable, which surfaced as 29 collection errors that looked like application
  breakage. `scripts/wsl_repair_env.sh` fixes it; `scripts/wsl_suite.sh` guarantees the cluster is
  up in the same invocation as the run; `scripts/wsl_check_migrations.sh` does the same for the
  migration check.
- [x] **4.8 Update two planner tests.** `done`. `test_media.py` pinned which platforms accept
  images and documents; Discord genuinely accepts both. One test was renamed because its name
  described the platform list of the day rather than the rule.

## Stage 5 — X threads — `not started`

- [ ] **5.1** OAuth 2.0 + PKCE connect flow with state verification and CSRF protection.
- [ ] **5.2** Token storage through `crypto.py`, replacing the single global `X_REFRESH_TOKEN`.
- [ ] **5.3** Thread splitting that respects the current documented character limit.
- [ ] **5.4** Sequential publish writing one `social_platform_post_data` row per post.
- [ ] **5.5** Resume that publishes only missing sequence numbers.
- [ ] **5.6** Partial-thread failure surfaced per post rather than per target.

The schema for 5.4 and 5.5 is already in place and tested (`uq_social_post_data_sequence`,
`social.record_post` returning `None` on conflict); only the X-specific publishing loop is absent.

## Stage 6 — Telegram and Reddit upgrades — `not started`

- [ ] **6.1** Move Telegram from the single global bot token to per-organisation encrypted tokens.
- [ ] **6.2** Multi-destination Telegram publishing through `social_destinations`.
- [ ] **6.3** `getMe` verification and channel administrator-permission checks as a `verify`.
- [ ] **6.4** Media groups and MarkdownV2 escaping tests.
- [ ] **6.5** Reddit integration-mode reporting surfaced on the dashboard.
- [ ] **6.6** Reddit manual-export fallback.
- [ ] **6.7** Move `connectors.py`'s three adapters into `social/` as providers, preserving
  behaviour. Deliberately deferred: those adapters are untracked, in-flight work, and rewriting
  them in the same change as adding Discord would make a regression impossible to attribute.

## Stage 7 — Operator surface — `not started`

- [ ] **7.1** `/admin/social` overview with per-platform readiness and active mode.
- [ ] **7.2** `/admin/social/accounts` with status, scopes, health and last successful post.
- [ ] **7.3** `/admin/social/destinations` with connect, verify, confirm and rules forms.
- [ ] **7.4** `/admin/social/compose` multi-destination composer with per-destination previews.
- [ ] **7.5** `/admin/social/calendar` with reschedule that leaves no duplicate job.
- [ ] **7.6** Nav entry "Social Publishing" under **Content**.
- [ ] **7.7** Account-group management and the three-identity positioning editor.

The data model for all of 7 exists; what is missing is HTML. The existing
`/admin/publishing` dashboard continues to serve approvals, scheduling and retry in the meantime,
so there is no loss of function — only of convenience.

## Stage 8 — Jobs and analytics — `not started`

- [ ] **8.1** `social_account_health_check` job writing `social_account_health`.
- [ ] **8.2** `social_analytics_sync` job, collecting only where the platform permits.
- [ ] **8.3** UTM construction carrying platform and account into attribution.
- [ ] **8.4** Unavailable-versus-zero rendering in analytics.

## Stage 9 — Deployment — `blocked`

- [ ] **9.1** Back up production PostgreSQL and verify the dump is non-empty.
- [ ] **9.2** Record the deployed commit and container image identifiers.
- [ ] **9.3** Apply migration 023 to production.
- [ ] **9.4** Deploy and restart only the affected services.
- [ ] **9.5** Verify health, admin login, publishing, jobs, n8n and media.

**Blocker:** no AWS credentials exist on this machine. `aws` is installed but `~/.aws` is absent
on both the Windows and WSL sides, and the only `AWS_*` variables present are `AWS_PAGER` and
`AWS_SDK_UA_APP_ID`. Docker is also absent, so nothing can be built or run locally either.
Requirement 15.3 and the brief both say to stop rather than deploy without a verified backup, so
this stage stops here. A runbook for an operator with credentials is in the completion report.
