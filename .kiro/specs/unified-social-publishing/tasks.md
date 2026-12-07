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

## Stage 5 — X threads

`social/x.py`. `connectors.publish_x` is unchanged and stays as the single-post path for
pre-destination targets; this module is the threading path, and `social.register()` deliberately
replaces `x` in `publishing.CONNECTORS` because the thread path is a superset.

- [x] **5.3 Thread splitting.** `done`. Explicit `---` markers are respected exactly and never
  re-split; otherwise the text is cut only at paragraph, sentence or word boundaries and packed
  greedily. No numbering is added and nothing is truncated — approved text is never edited.
  A word longer than one post is hard-cut rather than failing the whole thread. A thread over
  `X_MAX_THREAD_POSTS` is refused.
- [x] **5.4 Sequential publish.** `done, unverified against the live platform`. One
  `social_platform_post_data` row per post; each reply carries
  `reply.in_reply_to_tweet_id` of the previous id. A community id is set on the head only,
  because a reply inherits its parent's placement.
- [x] **5.5 Resume.** `done`. The loop walks sequence numbers, carries an already-recorded id
  forward as the reply target, and sends only what is missing. A fully published thread whose
  response was lost settles on the recorded head id without sending anything.
- [x] **5.6 Partial failure.** `done`. Returned as an error, so the target is marked `failed`
  with the earlier posts still recorded. Deliberately **not** reported as published even though
  the head post is publicly visible: a target marked `published` is one nobody will retry.
- [x] **5.7 Cost over the whole thread.** `done`. The estimate is the sum over every post still
  to send, and `creative.budget_refusal` sees that total before anything leaves the process.
  Spend is recorded per post after each is confirmed and keyed `:seq:N`, so a resumed thread
  pays for the two that are new and not for all five again.
- [x] **5.8 Verification.** `done, unverified against the live platform`. `GET /2/users/me`
  reports the handle, and a mismatch against the destination's recorded handle is refused — a
  mislabelled account is how a technical thread lands on the brand-news handle.
- [x] **5.9 Media honesty.** `done`. X media upload is a separate chunked endpoint that neither
  this nor `connectors.publish_x` implements, so a target carrying an asset is refused with that
  stated rather than published as text with the image silently missing.
- [x] **5.1 OAuth 2.0 + PKCE with `state`.** `done`. `social/oauth.py`, migration 027. Four refusals close the CSRF: a state never issued, one already used, one expired, one belonging to another organisation. Single use is atomic (`UPDATE ... WHERE used_at IS NULL`), because a callback URL survives in history, referrers and proxy logs. PKCE for X, deliberately omitted for Reddit which does not document it.
- [x] **5.2 Per-account encrypted tokens.** `done`. Stored in `social_accounts.token_ciphertext` through `crypto.py`, one per account per organisation, and the rotated refresh token is written back � which fixes a real failure, not a tidiness one: X rotates on every use and the old pasted-token arrangement worked until it rotated and then stopped. `X_REFRESH_TOKEN` and `REDDIT_REFRESH_TOKEN` remain deployment-wide fallbacks so an existing install keeps working.
  `connectors._x_token` currently warns when X rotates the refresh token because this process
  cannot persist it; `crypto.py` now exists, so the store it needs does too.
- [x] **5.10 X media upload.** `done, unverified against the live platform`. Chunked INIT/APPEND/FINALIZE with STATUS polling that honours X's own `check_after_secs`. Attached to the head post only, because X shows media against the post carrying it. A failed upload refuses the whole post rather than publishing the text � the reviewer approved a post *with* the chart in it. A resumed thread does not upload again.

## Stage 6 — Telegram and Reddit upgrades

`social/telegram.py`. `connectors.publish_telegram` is unchanged, and `publish` hands a target
that names no destination straight back to it, so the pre-destination single-chat path keeps its
exact behaviour rather than being reimplemented.

- [x] **6.1 Per-organisation encrypted tokens.** `done`. Three sources, most specific first: the
  destination's own `secret_ciphertext`, the account's `token_ciphertext`, then
  `TELEGRAM_BOT_TOKEN`. A decryption failure is **reported, not skipped** — falling through to
  the next source would publish from the wrong bot. The env fallback is kept so an existing
  deployment keeps working after this lands and migrates when convenient.
- [x] **6.2 Multi-destination publishing.** `done, unverified against the live platform`. The
  chat id comes from the destination, so one bot serves an announcements channel, a community
  group and a founders group as one credential.
- [x] **6.3 Real permission checks.** `done, unverified against the live platform`. `getMe`,
  `getChat` and `getChatMember` — three calls because they fail for three different reasons. For
  a channel, `administrator` is not enough: `can_post_messages` is required and its absence is
  reported as a separate right to grant, which is the commonest cause of a failed channel post.
- [x] **6.4 MarkdownV2 and HTML escaping.** `done`. `escape_markdown_v2` covers all eighteen
  reserved characters plus backslash; `escape_html` covers the three Telegram's subset needs and
  deliberately leaves quotes alone. With a parse mode set and escaping off, an unescaped reserved
  character is a refusal naming the character and its position rather than a Telegram 400.
  Escaping runs before the length check, because escaping makes text longer.
- [x] **6.8 Rate limits.** `done`. `parameters.retry_after` from Telegram's own response, floored
  at 1s and capped at 900s, on a `ConnectorError` subclass.
- [x] **6.4b Media groups.** `done`. The schema limitation that blocked this was lifted by
  migration `029_social_content_item_assets.sql`, an ordered join table rather than extra columns
  on `social_content_items`. `social.set_assets` writes that list **and** keeps
  `social_content_items.asset_id` pointing at the first asset, which is the property that made
  this safe to add: Discord, Reddit and X read that one column through `connectors._asset_of` and
  were not taught anything, so they go on publishing the leading file rather than nothing or a
  random one. No backfill — `social.assets_of` treats an empty join table as "the single asset",
  so every item composed before the migration answers exactly as it did.
  `telegram._send_group` then implements the four Bot API rules that each produce a *wrong post*
  rather than an error if missed: 2–10 items; documents and audio never mixed with photos and
  video; the caption on the first item only; and a reply that is an **array** of messages, which
  `_call_list` reads because `_call` unwraps only a single `result` object. Each message gets its
  own `social_platform_post_data` row by sequence, so a retry resumes the way a thread does, and
  the reported URL is the first message because that is where an album's public link points.
  A group of one is still `sendPhoto`: a group of one is not a group. Eleven files, or a mixture
  Telegram would reject, is refused *before* anything is pulled out of storage. The composer
  picks files by typing a position beside each one — order is content, and three charts in the
  wrong sequence is a worse post than no charts.
- [x] **6.5 Reddit integration-mode reporting.** `done`. `social/reddit.py` reports one of
  `disabled`, `manual` or `api`, and the overview prints it beside the platform name.
  `REDDIT_COMMERCIAL_APPROVAL_STATUS` is a **gate, not a label**: only `approved` or
  `approved_*` permits API mode, by allowlist, so a typo or a hopeful "pending" stays manual.
  Credentials alone are never permission. **No Devvit mode is offered**, because Devvit has its
  own application model and per-community installation and is not a near-equivalent of API
  posting.
- [x] **6.6 Manual export.** `done`. `manual_pack()` plus `GET /admin/social/export/{target_id}`
  render the title, body, submit URL, media to attach and the community's rules *beside* the
  text — an operator posting by hand is the person those rules apply to. The page states that it
  marks nothing published, because only the platform's own confirmation does.
- [x] **6.9 Manual mode makes automation impossible, not merely discouraged.** `done`.
  `readiness().ok` is false in manual mode, so `social.register()` leaves Reddit out of
  `publishing.CONNECTORS` and the dispatcher refuses with the platform's own note. Part 4.2
  enforced by the registry.
- [x] **6.10 No grey-area workaround.** `done`. In manual mode `verify` does **not** read
  Reddit's public `.json` endpoints to get a subreddit's rules without credentials. That would be
  the easy answer and it is a grey area for commercial use; instead the verdict says the rules
  must be recorded by a person, which the destination model already supports and which produces a
  better record because it includes what the person checked.
- [x] **6.11 The community gates are wired into the publish path.** `done`, and this closed a
  real gap: `destination_block` and `duplicate_block` were written and tested in an earlier stage
  but reachable only from the dashboard, so a publish could proceed to a destination nobody had
  confirmed. `social.pre_publish_block()` is now called by all four providers.
  `promotional=True` for Reddit only — Part 4.4 wants a recorded answer on whether promotion is
  permitted in a community; the company's own Discord and Telegram channels are gated on the
  confirmation instead.
- [x] **6.7 Reddit is one module.** `done`. The submit, token exchange and S3 media lease moved verbatim into `social/reddit.py`; `connectors.IMPLEMENTED` no longer carries a reddit entry, so `social.register()` is its only registration path � which is what lets the authorisation gate withhold an automated route entirely. Shared HTTP and multipart helpers stay in `connectors`, because duplicating generic code to finish a move would be the actual mistake.
- [x] **6.7 note.** The gates and the
  mode reporting live there now and delegate to it; the submit, media lease and S3 upload stay
  where they are, because rewriting a working upload path to finish a refactor risks a regression
  in the part that is hardest to test without credentials.

## Stage 7 — Operator surface

`socialui.py`, kept separate from `social/` for the same reason `veostudio.py` is separate from
`veo.py`: the package holds the model and the adapters and stays free of HTML.

This surface governs *destinations*. It deliberately does **not** duplicate the approval queue,
the metadata editor, scheduling, retry or publishing history — those are `/admin/publishing` and
stay there, because a second approval screen is a second place to approve.

- [x] **7.1 `/admin/social` overview.** `done`. Per-platform readiness and the live integration
  route, both read from the provider so setup instructions cannot drift out of date here.
  Destination counts by state. Reports a missing encryption key.
- [x] **7.2 `/admin/social/accounts`.** `done`. Platform, account, marketing identity, status,
  latest health verdict, destination count, last successful publish. Connect form records
  identity, audience and tone; it takes no credential.
- [x] **7.3 `/admin/social/destinations`.** `done`. Per-destination governance card showing the
  blocking reason in full, the stored-secret fingerprint, permissions, frequency gap and
  community rules; forms to add, verify, record rules and confirm posting permission.
- [x] **7.6 Nav entry.** `done`. "Social publishing" under **Content**, `order_hint` 26, so
  nothing an existing role saw moves relative to anything else.
- [x] **7.4 `/admin/social/compose`.** `done`. One brief, destinations grouped by platform with
  each one's gate state shown, optional schedule intent, optional tracked link, optional
  per-destination AI drafting with an angle.

  **The screen ends at creation, deliberately.** It creates one item with one target per chosen
  destination and redirects to `/admin/publishing/{item_id}`, which already owns per-destination
  editing, previews, validation, approval, scheduling and retry. Rebuilding any of that would be
  a second place to approve.

  **It never writes targets itself.** `publishing.create_item` gained an additive `destinations`
  parameter, because that module is the only writer of `social_platform_targets` and
  `social_approvals` — a composer that inserted its own targets could insert one that says
  `approved`. The composer supplies content; `create_item` decides what a target is.

  **An editor composes; a manager approves and schedules.** A submitted time lands on the item as
  intent, not on the targets: writing `scheduled_at` on a target would be an editor scheduling a
  publication.

  **A failed AI draft falls back to the master brief for that destination and says so** in the
  approval note. Losing one platform's phrasing beats losing the campaign, as long as the
  operator is told — and every version is editable before approval regardless.
- [x] **7.5 `/admin/social/calendar`.** `done`. Day, week and month views; filters by platform,
  destination, campaign and state; scheduled destinations at their time and published ones at
  when they went. A target still being prepared has no time and is deliberately absent — placing
  it on today would invent a schedule nobody set.

  Times render in `DISPLAY_TZ`, which is named on the page. The brief asks for the
  *organisation's* timezone; there is no per-organisation zone column, and adding one is a change
  to `organisations` that should be taken on its own rather than inside a calendar.

  **Reschedule is `publishing.reschedule`**, a new function there because it writes targets,
  approvals and the job queue. It closes the hazard requirement 13 names, which is a real
  sequence: `sweep_due` enqueues `publish_target` as soon as `scheduled_at <= now()`, so a
  destination whose time has passed may already have a *queued* job, and moving its time later
  without touching that job publishes it at the old time anyway. So a queued job is cancelled
  **first**, then `release_publish_key` frees the key, then the time moves — releasing first
  would let a concurrent sweep enqueue a second job while the first was still queued.

  Cancel-and-re-enqueue rather than mutating the job row, so both actions appear on
  `/admin/jobs` and in the audit trail; a mutated row loses the fact that a publication was once
  imminent.

  **A running publish is refused with a 409**, not rescheduled. Cancelling the row would not
  recall the request already in flight, and moving the time would invite a second publication of
  the same destination once the key was released. There is no safe reschedule of a publish that
  is already happening, so it says so rather than guessing.

  Cancellation is not duplicated here: `publishing.cancel` already exists, already refuses to
  touch a published destination, and is reachable from the item page the calendar links to.
- [x] **7.7 Identity editor.** `done`. `/admin/social/accounts/{id}` edits `identity_key`, `audience`, `tone`, `content_pillars` and `posting_days`, and shows the account's destinations and health history. Pillars are a fixed vocabulary rather than free text, because they exist to be compared and free text produces "Education", "educational" and "edu" in three rows no report can group. Previously
  (`content_pillars` and `posting_days` are in the schema but not yet editable).

### Two conventions this stage had to discover

**One path, one minimum role.** `test_prop_route_roles` asserts it. `POST` to a collection path
that is `viewer` to read declares two minimums and fails the property, correctly — so destination
creation lives at `/admin/social/destinations/create`, matching the existing verb-path shape
(`/admin/publishing/{id}/approve`). This differs from the REST shape Part 17 suggested, and the
existing convention won because the brief also says to inspect the route structure first.

**No CSRF token.** Every admin POST in this application relies on the session cookie being
`samesite=lax`, which browsers do not send on a cross-site form POST. A token for this one module
would imply the other dozen are protected when they are not. Requirement 13.4's OAuth `state`
verification is a genuinely different mechanism and is outstanding with Stage 5, not stubbed.

## Stage 8 — Jobs and analytics

Migration `026_social_metrics.sql` plus `social/sweeps.py`. The queue is unchanged: `sweeps.py`
registers two `@jobs.handler` workers and two producers in `jobs._SWEEPS`, which is the
producer/worker split `publishing.sweep_due`/`publish_due` already uses.

- [x] **8.1 `social_account_health_check`.** `done`. One job per destination, writing the verdict
  and an append-only `social_account_health` row **including when the verdict is bad** — "when
  did this start failing" is unanswerable from a column that gets overwritten, and an
  intermittent credential is invisible in one. Interval-gated at
  `SOCIAL_HEALTH_INTERVAL_HOURS`, because verifying costs authenticated calls and on X those come
  out of the rate limit publishing needs. Platforms whose provider cannot verify are not swept at
  all, so the history does not fill with honest "cannot check" noise.
- [x] **8.2 `social_analytics_sync`.** `done`. Collection backs off with post age — hourly for a
  day, daily for a week, then weekly to `SOCIAL_ANALYTICS_HORIZON_DAYS`. Per-platform collectors:
  X sums `public_metrics` across a thread (one piece of content, so one set of figures); Reddit
  reads score, comments, crossposts, upvote ratio **and whether the post was removed or locked**,
  which is where `readiness()`'s warning that a submit can succeed and be removed later becomes
  visible; Discord reads reaction totals, and only with a bot token because a webhook can write
  and not read.
- [x] **8.3 UTM attribution.** `done`. `social.utm_url()` puts the platform in `utm_source`, the
  destination in `utm_content`, the marketing identity in `utm_term` and the item id in
  `utm_campaign` — the id because two campaigns are routinely titled the same thing a month
  apart. Existing non-UTM parameters survive, existing UTM parameters are replaced, and calling
  it twice is stable. `social_platform_targets.tracked_url` records what was offered.
  **It is never applied to a body automatically**: rewriting approved text to inject a link
  would publish something the reviewer did not see.
- [x] **8.4 Unavailable versus zero.** `done`, and it is the shape of the table rather than a
  rendering rule. `social_post_metrics.available` plus `unavailable_reason` makes three states
  distinguishable: an available zero, an unavailable metric with its reason, and no row because
  nobody has looked. Telegram is the case that makes it real — the Bot API has no method for a
  past message's views or reactions, so its provider has no `metrics` callable and collection
  says so in words. Reporting 0 views on a channel post thousands saw would be the fabricated
  analytic requirement 12.2 forbids.
- [x] **8.5 Analytics page.** `done`. `/admin/social/analytics` shows every figure against its denominator � measured, unavailable, not yet collected � because requirement 12.2 forbids an unavailable metric reading as a zero. No chart and no cross-platform total: Reddit's score goes negative, X's impressions are views, a Discord reaction total is neither. Previously
  yet. Deliberately deferred to the composer and calendar stage rather than adding half a metrics
  panel to the export page, which is Reddit-only and the wrong home for it.
- [x] **8.6 Click attribution.** `done`, on its own path. The decision this was waiting on was
  taken deliberately: social clicks get their own table, `social_clicks` (migration 028), and the
  affiliate `clicks`/`attributions` tables are not touched. A third `kind` would have put rows
  with no affiliate and no referrer into the tables the payout engine reads, meaning every join
  and aggregate in that path needed a new excluding predicate — and forgetting one pays the wrong
  person, which is the one class of bug here that a later deploy cannot fix. The cost is that a
  cross-channel report reads two tables; that trade is the right way round.
  `/s/{target_id}` is public and unauthenticated because strangers click it. The destination is
  read **only** from the `tracked_url` column, never from a query parameter: an open redirect on
  this domain would let anyone launder a phishing link behind it. An unknown target forwards to
  the site rather than showing a 404 at a prospect. The click id travels on as `vq_sclick` rather
  than `vq_click`, so an endpoint that received one cannot look it up in the affiliate table and
  silently find nothing. UTM values are stored **as they arrived**, because a link an operator
  edited by hand is the interesting case. The analytics page counts clicks as plain numbers —
  zero means zero, which is not the three-way distinction metrics need, because a click either
  passed through our redirect or did not.
  What is still **not** joined is the funnel after the click: registrations, trials and paid
  subscriptions. Tying a signup to a social click means writing to `attributions`, one row per
  user with first touch winning, and that is a decision about the money model rather than about
  analytics. The page says so rather than implying otherwise.

## Stage 9 — Deployment

- [ ] **9.1** Back up production PostgreSQL and verify the dump is non-empty.
- [ ] **9.2** Record the deployed commit and container image identifiers.
- [ ] **9.3** Apply migrations 023, 026, 027, 028 and 029 to production. All five are additive and idempotent; `migrate.run()` applies them on container start, so starting the new image *is* applying them.
- [ ] **9.4** Deploy and restart only the affected services.
- [ ] **9.5** Verify health, admin login, publishing, jobs, n8n and media.
- [ ] **9.6** Create `/vyomquant-growth/SOCIAL_SECRET_KEY` as a SecureString before any social
  credential is stored. Without it `crypto.available()` is false, so a destination cannot hold a
  token and `social/accounts` says so instead of storing anything in the clear.

**The earlier blocker was wrong.** This stage was recorded as blocked because `~/.aws` appeared
absent. It is not: the `vq-admin` profile is `user/vq-deployer` with AdministratorAccess in
account 273709947018, `ap-south-1`, and `ssm:SendCommand` is allowed on instance
`i-0e56f710bca007605`. The earlier finding came from reading empty shell output as an empty
result. The `default` profile is `user/github-actions`, which **is** denied `ssm:SendCommand`, and
testing only that profile is how the mistake was made. Deploy runs through
`infra/powershell/Deploy-GrowthOS.ps1` with `-ProfileName vq-admin`; there is no SSH by policy.

## Stage 10 — More networks, and content on a clock

- [x] **10.1 Four more providers.** `done, unverified against the live platform`. `social/bluesky.py`
  (AT Protocol, app password, byte-offset link facets, one image), `social/mastodon.py` (any
  instance, `https` only, native `Idempotency-Key`, media upload with 202 polling),
  `social/linkedin.py` (Posts API, little-text-format escaping, post id read from `x-restli-id`,
  media refused rather than dropped) and `social/devto.py` (Markdown article, tags/canonical/draft
  from target options). Shared HTTP in `social/rest.py`, mapping 401 → `TokenExpired` and
  429 → `RateLimited` so the existing verify/job paths handle them unchanged. Each is off until
  `<PLATFORM>_ENABLED=true`.
- [x] **10.2 The connect UI listed four of eleven platforms.** `done`. `socialui.MANAGED` only
  named Discord, Telegram, Reddit and X, so Facebook, Instagram and Threads — whose providers
  existed and were tested — could not be given a destination from the interface. All eleven are
  now manageable, each with a place-identifier hint.
- [x] **10.3 Content autopilot.** `done`. `autopilot.py` + migration 032. A *plan* (destinations,
  cadence, angles, optional topic pool) is swept on every jobs tick; each firing generates one
  draft per destination with `llm.draft_content` and files it through `publishing.create_item`.
  Nothing publishes without approval unless the plan was created by the organisation **owner** and
  set to auto-approve, in which case it still goes through `publishing.approve` (compliance gate,
  limits, destination rules) and is then scheduled at the plan's post hour. Off unless
  `AUTOPILOT_ENABLED=true`; bounded by `AUTOPILOT_MAX_PER_TICK`; each slot is claimed with a
  guarded UPDATE so it cannot fire twice. `/admin/autopilot` manages plans and shows run history,
  including failures and the destinations that were skipped and why.
- [x] **10.4 Superseded by Stage 11.**

## Stage 11 — Every format, every requested platform

- [x] **11.1 YouTube uploads.** `done, unverified against the live platform`. `social/youtube.py`:
  OAuth refresh-token exchange, resumable chunked upload streamed from disk (308 handled as Resume
  Incomplete, not followed as a redirect), Shorts via `options.short`, synthetic-media disclosure,
  optional custom thumbnail, channel-mismatch refusal in `verify`, view/like/comment metrics.
  An unaudited Google Cloud project can only upload private videos; readiness says so.
- [x] **11.2 Instagram carousels.** An item with 2–10 assets publishes as child containers plus a
  CAROUSEL parent, in album order. Single image and Reels are unchanged.
- [x] **11.3 X Communities.** A destination of type `group` whose identifier is a community id (or
  URL) posts into that community; X is now a many-destination platform.
- [x] **11.4 WhatsApp Channels and TradingView Ideas.** Neither has a publishing API, and browser
  automation breaches both platforms' terms, so they are manual-pack providers: content is
  generated and approved like any other, never scheduled, and listed on
  `/admin/social/manual-queue` with a copy-and-paste pack per post.
- [x] **11.5 Carousel rendering.** `carousel.py`: model-written slides drawn to 1080x1350 branded
  PNGs with Pillow on the worker, stored as media assets; the last slide carries the ASCI
  disclaimer.
- [x] **11.6 Autopilot formats.** Migration 033. `text` (as before), `carousel` (render job, then
  one item with the slides attached in order and per-platform captions) and `video` (starts a
  `video.py` pipeline run -- script, edge-tts voiceover, b-roll, FFmpeg render, SEO; when it
  reaches review the sweep files the long cut for YouTube and the vertical short for Shorts,
  Reels, Threads, X, Telegram, Discord and the rest, using the SEO package as YouTube metadata).
  Manual destinations are approved but never scheduled.
- [ ] **11.7 Not built.** TikTok (Content Posting API requires an app audit before posts are
  public) and Pinterest. LinkedIn image/video upload is still refused rather than dropped.

## Stage 12 — One guided pipeline, configured from the UI

- [x] **12.1 Settings from the UI.** `settings.py` + `sql/034_settings_pipeline.sql`. An allowlisted
  catalogue of the existing environment variables; secrets stored with `crypto.encrypt`; applied
  to `os.environ` at boot, on a 20-second refresh in the web process and every worker tick;
  connectors re-registered on change. Clearing restores the server environment's value.
- [x] **12.2 Media worker heartbeat** (`worker_heartbeats`) with capabilities, and automatic
  routing of heavy jobs to a live worker when the web host has no FFmpeg and
  `JOB_EXCLUDE_KINDS` is unset.
- [x] **12.3 YouTube "Connect account"** through `social/oauth.py` (offline access, PKCE);
  redirect URIs default from `GROWTH_PUBLIC_URL` for X, Reddit and YouTube.
- [x] **12.4 `/admin/pipeline`**: Setup, Create (one-off runs via `autopilot.run_once`), Review,
  Publish, Results. Tests: `tests/test_pipeline_setup.py`.
