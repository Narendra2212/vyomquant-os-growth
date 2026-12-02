# Creative Production Integrations — Design

## 0. Shape of the change

Four providers, one dashboard, and no new infrastructure. The split follows the boundary this
codebase already draws twice (`storage.py`/`media.py`, `veo.py`/`veostudio.py`): a **provider
adapter** that holds no database handle, no FastAPI dependency and no HTML, and an
**orchestrator** that owns the rows, the jobs and the pages.

```
provider adapters (pure, unit-testable without a database)
  growth_api/app/vizard.py          Vizard AI: config, validation, submit, poll, fetch, errors
  growth_api/app/adobe_express.py   Adobe Express: integration state, brand kit, SDK config
  growth_api/app/veo.py             (exists) Google Veo 3.1

orchestrators (rows, jobs, HTML)
  growth_api/app/creative.py        Creative Production Studio: dashboard, Vizard + usage jobs
  growth_api/app/obsdevice.py       OBS device enrolment, command queue, resumable upload
  growth_api/app/veostudio.py       (exists) Veo packs

off-host
  desktop_agent/obs_agent/          Windows agent: obs-websocket client + outbound HTTPS poller
```

Nothing is replaced. `jobs.py` gains handler-module registrations and heavy-kind names,
`nav.py` gains one page entry, `main.py` includes two routers, `storage.py` gains a signed-URL
function and the Matroska container, `media.py` gains a provider filter, and `video.py` learns
that Vizard clips and OBS recordings are usable visual sources. Everything else is additive.

---

## 1. Why the OBS integration is an agent and not a server feature

OBS runs on a desktop, holds a capture of that desktop's screen, and listens on
`127.0.0.1:4455`. The production API host is a 2 GB Lightsail instance in `ap-south-1`. There is
no sense in which the server can "connect to OBS": it would need an inbound route to the
operator's machine, which means either exposing port 4455 to the internet or running a tunnel —
both of which turn a local recording tool into a remotely controllable screen recorder. That is
the threat model, and it is the reason the direction of every connection is inverted.

**The agent connects outbound, polls for work, and is the only thing that ever speaks to OBS.**

```
operator's Windows workstation                      AWS (ap-south-1)
┌────────────────────────────────┐                 ┌──────────────────────────┐
│ OBS Studio                     │                 │ growth-api (FastAPI)     │
│   obs-websocket 5.x            │                 │                          │
│   127.0.0.1:4455, password     │                 │  obs_devices             │
│         ▲                      │                 │  obs_commands            │
│         │ localhost only       │                 │  obs_recordings          │
│  ┌──────┴───────────────────┐  │   HTTPS (out)   │  obs_upload_sessions     │
│  │ obs_agent                ├──┼────────────────▶│  /obs/v1/*               │
│  │  password in Windows     │  │  Bearer device  │                          │
│  │  Credential Manager      │  │  token          │  media_assets            │
│  └──────────────────────────┘  │                 │                          │
└────────────────────────────────┘                 └──────────────────────────┘
```

Consequences that fall out of this and are therefore not separately designed:

- Port 4455 is never exposed, because nothing needs to reach it but a process on the same host.
- The OBS password never leaves the machine, because the only code that needs it runs there.
- Growth OS cannot be used to record an operator's screen on demand, because every command is
  *pulled* by an agent the operator installed and can stop.
- The agent is not a Growth OS dependency: no route, job or startup path requires a device to
  exist. `obs.capabilities()` reports "no device enrolled" and the dashboard renders that.

### 1.1 Device enrolment and authentication

A three-step handshake, because the operator's machine must prove it was authorised by a human
with an admin role, and an agent must be revocable without rotating anything else.

1. **Admin mints an enrolment code** at `/admin/creative/obs` (`admin` role). The code is a
   32-byte URL-safe secret shown exactly once. The row stores `sha256(code)`, the org, the
   minting user, and a 30-minute expiry.
2. **Agent redeems it**: `POST /obs/v1/enrol {code, device_name, operating_system, agent_version}`.
   On success the server creates an `obs_devices` row with `device_status='pending'` and returns
   a device token (32 bytes, stored as `sha256`). The code is burned on first use.
3. **Admin approves the device**, moving it to `approved`. Until then the device may send
   heartbeats and read its own status and nothing else — it receives no commands.

The device token is a bearer credential presented as `Authorization: Bearer <token>` on every
agent call, matched by digest, and bounded by `token_expires_at` (default 30 days,
`OBS_DEVICE_TOKEN_DAYS`). `POST /obs/v1/heartbeat` returns a rotated token when the current one
is within its last quarter, so a long-lived agent re-credentials itself without an operator.
Revocation sets `revoked_at`; every authenticated lookup filters on `revoked_at IS NULL AND
device_status='approved'`, so revocation takes effect on the next request with no cache to
invalidate.

Why a hash and not a signed token: a hash lets revocation be a row update rather than a
blocklist, and this system already stores session tokens exactly this way (`auth._h`).

### 1.2 The command allow-list, enforced twice

Growth OS never sends an obs-websocket request name. It sends an *operation* from a closed
vocabulary, and the agent maps that to the protocol:

| Operation | obs-websocket 5.x request |
|---|---|
| `status` | `GetRecordStatus`, `GetVersion`, `GetCurrentProgramScene` |
| `start` | `StartRecord` |
| `stop` | `StopRecord` (returns `outputPath`) |
| `pause` | `PauseRecord` |
| `resume` | `ResumeRecord` |
| `list_scenes` | `GetSceneList` |
| `switch_scene` | `SetCurrentProgramScene` (scene must be in the device's authorised list) |

`obsdevice.ALLOWED_OPERATIONS` is the server-side closed set; a command row whose `operation`
is outside it cannot be inserted (CHECK constraint). The agent carries its own copy and refuses
anything it does not recognise, so a compromised server still cannot make the agent issue
`SetInputSettings`, `TriggerHotkeyByName` or any other obs-websocket request. Two independent
copies of one small list is the point: the second is the one that holds when the first is wrong.

Scene switching is further constrained to `obs_devices.authorised_scenes`, a text array an admin
sets. An empty array means no scene switching is permitted at all.

### 1.3 Command lifecycle

`obs_commands` is a small per-device queue, deliberately separate from `jobs`: its consumer is
an off-host process that polls over HTTP, not a worker that claims rows in PostgreSQL, and the
lease semantics differ (a command whose agent went offline should expire quickly, not be
retried by another worker).

```
queued ──(agent GET /obs/v1/commands)──▶ dispatched ──(agent POST result)──▶ completed
   │                                          │                          └─▶ failed
   └──(expire_seconds elapsed)────────────────┴────────────────────────────▶ expired
```

`GET /obs/v1/commands` claims with a conditional UPDATE (`WHERE status='queued'`) and returns at
most a handful, so two agent instances for one device cannot both execute a command. Commands
carry `expires_at`; a sweep job (`obs_sweep`) expires stale ones and marks devices whose last
heartbeat is older than `OBS_DEVICE_OFFLINE_SECONDS` as `offline`, which is how the dashboard
distinguishes "OBS is not running" from "the agent is not running".

### 1.4 Resumable upload, without weakening the existing validation

An OBS recording is routinely larger than `MEDIA_MAX_UPLOAD_BYTES` (512 MB), and a single POST
of a multi-gigabyte file over a domestic uplink will fail. The existing `storage.save_stream`
cannot help: the S3 path buffers the whole body in memory, and the browser form is a plain
multipart POST.

So uploads get a session, and the session reassembles on the server's disk *before* handing the
finished file to the existing validator:

```
POST /obs/v1/uploads            {recording_id, filename, bytes, sha256, chunk_bytes}
                                 → {upload_id, chunk_bytes, received_bytes}
PUT  /obs/v1/uploads/{id}/chunk?index=N   (raw body, ordered, idempotent per index)
                                 → {received_bytes, next_index}
POST /obs/v1/uploads/{id}/complete
                                 → verifies SHA-256, then storage.save_path(...)
                                 → registers media_assets, links obs_recordings
```

What this preserves, and why it is an extension rather than a bypass:

- **Every existing check still runs.** `complete` calls `storage.save_path`, which calls
  `save_stream`, which performs the extension allow-list, the magic-byte check, the SHA-256 and
  the size ceiling in one pass over the reassembled file. No new code decides whether a file is
  acceptable.
- **The ceiling is a separate, explicit variable.** `OBS_MAX_UPLOAD_BYTES` (default 4 GB) is
  passed as `max_bytes`; `MEDIA_MAX_UPLOAD_BYTES` keeps its value for browser uploads. Raising
  the general limit to accommodate recordings would have raised it for every upload form.
- **Resumption is free.** `received_bytes` is a column, chunks are appended in order, and a
  re-sent chunk at an index below the watermark is acknowledged without being written. An
  interrupted agent asks for the session and continues.
- **The digest is declared up front and verified at the end.** A mismatch fails the session and
  deletes the staged file; it does not reach storage.
- **Duplicates are refused before a byte moves.** `POST /uploads` checks
  `media.duplicate_of(org_id, sha256)` and returns the existing asset, so re-uploading a
  recording that is already in the library costs one request.

Staging happens under `OBS_UPLOAD_STAGING_DIR` (default a `creative-uploads` subdirectory of the
system temp directory), one file per session named by session id — never by a client-supplied
name. A stale-session sweep removes abandoned staging files.

### 1.5 Recording templates

Eight presets in `obsdevice.RECORDING_TEMPLATES`, each naming an intent, a suggested scene name,
a resolution, an FPS, a container and a default audio configuration. They are *suggestions
rendered in the UI and stored on the session*, and the agent applies them only after the
operator confirms, because requirement 2.9 forbids silently reconfiguring someone's OBS. A
template whose scene does not exist in OBS is reported as a mismatch rather than created.

### 1.6 Why `.mkv` is added to the storage allow-list

OBS records to Matroska by default, precisely because an `.mp4` truncated by a crash is
unplayable while an `.mkv` is not. Forcing the operator to change the container, or making the
agent remux (which needs FFmpeg on the workstation and rewrites the file the operator was told
was saved), are both worse than teaching storage about a container it can validate: Matroska has
an unambiguous four-byte EBML signature, `1A 45 DF A3`. So `ALLOWED_TYPES` gains
`.mkv → video/x-matroska` and `_MAGIC` gains its signature. `media._kind_of` already maps
`video/*` to `video`, so the existing schema-consistency test continues to hold.

---

## 2. Vizard AI

### 2.1 Provider contract, as documented

Transcribed into `vizard.py` constants from the current API reference, and commented there as
configuration rather than fact:

- Base `https://elb-api.vizard.ai/hvizard-server-front/open-api/v1/project`
- `POST /create`, header `VIZARDAI_API_KEY`, body requires `lang`, `preferLength`, `videoUrl`,
  `videoType`, and `ext` when `videoType` is 1 (remote file)
- `GET /query/{projectId}`, same header
- `code`: `2000` success, `1000` still processing, `4001` invalid key, `4002` failed, `4003`
  rate limited, `4004` unsupported format, `4005` broken/too long, `4006` illegal parameter,
  `4007` insufficient minutes, `4008` download failed, `4009` invalid URL, `4010` language
  undetectable
- `videos[]`: `videoId`, `videoUrl` (valid 7 days), `videoMsDuration`, `title`, `transcript`,
  `viralScore`, `viralReason`, `clipEditorUrl`
- `ratioOfClip`: 1 = 9:16, 2 = 1:1, 3 = 4:5, 4 = 16:9
- `preferLength`: 0 auto, 1 < 30 s, 2 = 30–60 s, 3 = 60–90 s, 4 = 90 s–3 min
- Recommended poll interval 30 s

The error taxonomy mirrors `veo.py`'s, because the orchestrator's only real question is
retry-or-not and that belongs in the type rather than in a string a handler matches on:
`VizardNotConfigured`, `VizardRequestInvalid`, `VizardAuthRejected`,
`VizardPlanLimited` (4007, insufficient minutes — needs a person, never retried),
`VizardRateLimited` (retryable), `VizardSourceUnreachable` (4008/4009, retryable once the URL is
re-signed), `VizardRefused` (4004/4005/4010, not retryable), `VizardTimeout`,
`VizardProviderError` (retryable).

### 2.2 Giving a private asset to a public provider

Vizard pulls the source over HTTP. Library media is private: S3 objects carry no public ACL and
the only read path is an authenticated FastAPI route. Two mechanisms, preferred in order:

1. **S3 presigned GET** — `storage.signed_url(key, expires_in)` when `MEDIA_BACKEND=s3`. The
   bytes go from S3 to Vizard and never touch the 2 GB API host. This is the production path.
2. **HMAC-signed grant route** — `GET /media/grant/{asset_id}?exp=…&sig=…`, verified with
   `hmac.compare_digest` over `f"{asset_id}:{exp}"` keyed by `GROWTH_SECRET`. Used for the local
   backend and for any deployment without S3. It streams through the existing `media._stream`
   machinery, so the organisation scoping of the row is still what decides which bytes exist.

Both expire in `VIZARD_SOURCE_URL_TTL_SECONDS` (default 3600 — long enough for Vizard to fetch a
large file, short enough that a leaked URL is not a standing grant). Neither is logged, rendered,
or stored: the grant is recomputed on each submission attempt, which also means a retry after the
seven-day `videoUrl` expiry re-signs rather than reusing a dead link.

The grant route is the one deliberately unauthenticated surface in this design, so it is
narrow by construction: one asset id, an expiry inside the signature, a constant-time compare,
no directory listing, no range of assets, `Content-Disposition: attachment`,
`X-Content-Type-Options: nosniff`, `X-Robots-Tag: noindex`, and an audit row on use. It is
equivalent in power to an S3 presigned URL, which is the mechanism it stands in for.

### 2.3 The job chain

`jobs.LEASE_MINUTES` is 15; a Vizard project takes minutes to tens of minutes. So the same
submit-then-poll shape `veostudio.py` established, for the same reason — a handler that blocked
would lose its lease, be reaped, be re-claimed, and submit a second billable project:

```
vizard_submit   claim 'queued' → 'submitted' (conditional UPDATE), sign source URL,
                POST /create, persist external_project_id, → 'processing', queue first poll
vizard_poll     GET /query/{id}; code 1000 → bump poll_count, queue next poll, return;
                code 2000 with videos → 'retrieving', queue retrieval;
                error code → terminal state by taxonomy
vizard_fetch    download each clip (SSRF-guarded), storage.save_path, register media_assets,
                insert vizard_clips, → 'completed' or 'partially_completed'
```

Idempotency keys are derived and prefixed per entity, so a cancel can target a whole chain with
one `LIKE` and a repeated tick re-derives a key that already exists:

- `vizard:project:{id}:submit`
- `vizard:project:{id}:poll:{poll_count}`
- `vizard:project:{id}:fetch`

Three guards against paying twice, matching the Veo module's reasoning:

1. `jobs.enqueue(idempotency_key=…)` returns the existing row rather than queueing a second job.
2. The claim is `UPDATE vizard_projects SET status='submitted' WHERE status='queued' RETURNING *`
   — two workers past guard 1 cannot both get a row.
3. `uq_vizard_projects_external` on `(org_id, external_project_id)` makes one provider project
   per row, so no retrieval bug can register a second set of clips for one submission.

And the case no guard fixes, handled by saying so: a worker that dies after `POST /create` but
before persisting `external_project_id` leaves a row in `submitted` whose project may already
have consumed account minutes. `vizard_sweep` moves it to `failed` with that written in the
error rather than back to `queued`, and the operator reconciles against the Vizard workspace.
`partially_completed` exists for the real case where some clips download and others do not.

Timeout is measured from `submitted_at`, not from the current poll, so a chain cannot extend its
own budget: `VIZARD_PROJECT_TIMEOUT_SECONDS`, default 5400.

### 2.4 Downloading clips safely

`videoUrl` is provider-supplied, which makes it untrusted input pointed at our network.
`creative._download_to()` therefore enforces: `https` only; resolve the host and reject loopback,
private, link-local, multicast and reserved addresses; cap redirects at three and re-validate
each hop; a byte ceiling (`VIZARD_MAX_CLIP_BYTES`, default 1 GB) enforced while streaming; and a
timeout. The same helper is used anywhere this feature fetches a remote URL, so there is one
SSRF control rather than one per call site.

### 2.5 Usage and cost, three-valued

Vizard bills in account upload-minutes, and its API does not return a per-project price. So
`creative_provider_usage` separates what is known from what is not:

- `units_consumed` + `unit` — e.g. 12.5 `source_minutes`. Measured, always written.
- `estimated_cost` — only when a per-minute rate is configured
  (`VIZARD_USD_PER_MINUTE`). `NULL` otherwise, and `NULL` renders as "unknown", never 0.
- `confirmed_cost` — only ever written from a reconciled invoice. Nothing in the application
  derives it from an estimate.

A zero would tell an operator a paid provider is free, which is the one thing the dashboard must
never say. `VIZARD_ENABLED` defaults to false for the same reason `VEO_ENABLED` does: an
ambient credential must not become spending because the code path existed.

Budget enforcement happens in the submit handler, not at creation, because creation is not when
money is spent and sibling submissions may have landed in between. A submission that would push
the campaign's month-to-date estimate past `creative_budgets.monthly_usd` — or the project past
`VIZARD_MAX_USD_PER_REQUEST` — is moved to `blocked` with the arithmetic in the message.

---

## 3. Adobe Express

### 3.1 State before capability

The Embed SDK requires credentials from the Adobe Developer Console, and a new integration
requires Adobe business approval before production use. The honest design therefore makes the
*state* the primary object and the capability conditional on it.

`adobe_express.integration_state()` returns exactly one of:

| State | Meaning |
|---|---|
| `not_configured` | `ADOBE_EXPRESS_ENABLED` is false |
| `approval_required` | enabled, but no approval has been recorded |
| `awaiting_access` | approval requested, Adobe has not granted it |
| `credentials_configured` | client id present, approval state not yet production |
| `development` | approved for development origins only |
| `production_approved` | approved for production, client id present |
| `disconnected` | configured, but the last SDK handshake failed |
| `error` | configuration is contradictory — the reason names the variable |

Only `development` and `production_approved` load the SDK, and only then behind
`ADOBE_EXPRESS_SDK_ENABLED`. Until then `/admin/creative/adobe` renders the module as an
unavailable integration with the exact steps to obtain access — it does not render a disabled
button that implies the feature is one click away.

### 3.2 What reaches the browser

Only `ADOBE_EXPRESS_CLIENT_ID`, which Adobe documents as the public API key, plus the SDK script
URL and the redirect origin. `adobe_express.public_config()` is the only function that produces
browser-visible configuration and it is a closed dict with no passthrough, so a secret cannot be
added to it by accident. `ADOBE_EXPRESS_CLIENT_SECRET` and any technical-account credential are
read only by server-side code, are listed in `safe.FIRST_PARTY_SECRET_ENVS` so the log filter
scrubs them, and are never placed in a template.

### 3.3 The fallback that has to be useful

Because approval is pending and may remain so, the manual workflow is the primary implemented
path, not a stub: an operator designs in Adobe Express in their own browser, exports a PNG, JPEG
or PDF, and uploads it at `/admin/creative/adobe/import` with a campaign, a design kind
(`social_post`, `youtube_thumbnail`, `instagram_carousel`, `linkedin_graphic`, `poster`,
`banner`, `cover`), an optional external design URL and a note. That creates an
`adobe_express_sessions` row with `session_status='imported'` and a `media_assets` row with
`provider='adobe_express'`, so the asset is indistinguishable downstream from one an approved SDK
would have produced. When approval lands, the SDK path writes the same rows and nothing
downstream changes.

### 3.4 Brand kit

`adobe_brand_kits` holds one editable JSONB configuration per organisation with the nine
documented sections. Asset references are `media_assets` ids, so the kit cannot contain an
invented logo — it can only point at a file an operator already approved into the library.
`adobe_express.DEFAULT_BRAND_KIT` is a skeleton with empty asset lists and no colour values
presented as official; the dashboard labels unset sections as unset.

### 3.5 Express API, assessed separately

The Embed SDK (interactive editing in a host application) and the Express/Firefly Services API
(server-to-server content operations) are different products with different entitlements. The
adapter therefore carries two independent probes — `embed_sdk_status()` and `express_api_status()`
— and the dashboard reports them separately. No Express API operation is implemented, because no
credential exists to verify one against; the adapter states that rather than shipping an
unverified client.

---

## 4. Pipeline integration

### 4.1 One library, one renderer

Every provider's output lands as a `media_assets` row through `storage.save_path`, so
`/admin/media` lists it, `media.plan_variants` can target it, and `video._visual_track` can
compose it with one FFmpeg filter chain that knows nothing about where a clip came from. This is
the property that made Veo integration not add a renderer, and it is preserved.

`media_assets` gains one column, `provider TEXT`, with a CHECK over the closed vocabulary
`upload, obs, veo, vizard, adobe_express, pexels, render, tts`. `origin` keeps its existing
three values and its existing meaning; `provider` answers the finer question the creative library
filters ask. `list_assets` gains an optional `provider` filter drawn from the same closed set,
and because it already does `SELECT a.*`, the column flows to the UI without further change.

Existing rows keep `provider IS NULL`, which renders as "unspecified" — a backfill would have to
guess, and guessing provenance is worse than admitting it is unknown.

### 4.2 Creative sessions tie a campaign together

`creative_sessions` is the join between a campaign and the work done for it across providers:
one row per operator action (`obs_recording`, `veo_generation`, `vizard_clipping`,
`adobe_design`, `ffmpeg_composition`), carrying `campaign_id`, `provider`, `status` and a JSONB
`configuration`. It is a *history and provenance* table, not a second state machine — the
authoritative state of a Vizard project is `vizard_projects.status`, and the session points at
it. This keeps the dashboard's "generation and processing history" one query while avoiding two
sources of truth for the same status.

"Campaign" in this schema is `video_projects` — the existing pipeline's unit, which already
groups a script, a voiceover, b-roll, a render and shorts. `campaign_id` is therefore
`video_projects(id) ON DELETE SET NULL`: deleting a project must not delete the record of what
was bought from a provider.

### 4.3 Feeding the FFmpeg stage

`video._visual_source()` currently clamps to `veo`, `pexels` or `mixed`. It gains `creative`,
which collects ready clips from every creative provider for the project in a deterministic order
(OBS recordings first as real product footage, then Veo scenes, then Vizard clips), and `mixed`
is widened to include them. The collection function lives in `creative.ready_clips_for_project()`
and is imported inside the function that needs it, matching the deferred-import pattern
`video._veo_clips` already uses to avoid an import cycle.

No FFmpeg code changes. A clip from Vizard is a stored MP4 with a storage key, exactly like a
Pexels download, and `_visual_track` scales, crops and concatenates it with the same chain.

### 4.4 Compliance and approval

Unchanged, and that is the design. A creative asset is not publishable by virtue of existing: it
becomes public only through `publishing.create_item`, which runs `compliance.check` and opens the
existing approval queue. Nothing in `creative.py`, `obsdevice.py`, `vizard.py` or
`adobe_express.py` calls a social platform, and no route in them writes `social_platform_targets`.

Two provider-specific controls extend the gate where the text gate structurally cannot see:

- `vizard.instruction_problems()` applies `veo.PROMPT_BLOCK_PATTERNS` to the `keywords` and
  headline instruction fields, because "clip the part where he explains the 87% win rate" is a
  request for a fabricated performance claim rendered as a subtitle, and no banned phrase would
  appear in the narration the gate checks.
- Imported Adobe designs and Vizard clips are registered with `approval_state='unapproved'`
  derived from the absence of an approved `social_content_items` row, so the library filter in
  requirement 8.1 is answerable without a second approval table.

---

## 5. Jobs

New kinds, all registered in `creative.py` / `obsdevice.py` and added to `jobs._HANDLER_MODULES`:

| Kind | Heavy | Purpose | Max attempts |
|---|---|---|---|
| `vizard_submit` | yes | billable submission, conditional claim | 3 |
| `vizard_poll` | yes | self-rescheduling status chain | 3 |
| `vizard_fetch` | yes | download clips, register assets | 3 |
| `vizard_sweep` | no | expire stranded submissions | 1 |
| `obs_upload_finalise` | yes | probe and register a completed recording | 3 |
| `obs_sweep` | no | expire commands, mark devices offline, clean staging | 1 |
| `adobe_asset_import` | yes | register an imported design, probe it | 3 |
| `creative_usage_rollup` | no | monthly and campaign usage aggregation | 2 |

Heavy kinds join `jobs.HEAVY_KINDS` so a deployment that sets `JOB_EXCLUDE_KINDS=heavy` keeps
them on the worker host. The sweeps are light and are reachable through
`POST /creative/sweep` (guarded by `require_key`) so the existing n8n background workflow can
drive them, in the shape `tasks.py`'s deadline sweep already uses.

Every enqueue passes an explicit `org_id`, a derived prefixed idempotency key and a deliberate
`max_attempts`, and carries only entity ids in the payload — org, user and credentials are
re-read from the owning row inside the handler, because a payload is untrusted input.

The requesting user id is carried on the feature rows (`vizard_projects.requested_by`,
`obs_recordings.user_id`, `creative_sessions.user_id`) rather than on `jobs`, because `jobs` has
no actor column and adding one would alter a table an earlier migration owns.

---

## 6. Schema (`019_creative_production.sql`)

Nine tables, one column addition, all additive and idempotent. Full DDL lives in the migration
with its reasoning inline; the shape is:

- `creative_sessions` — provenance and history across providers
- `obs_devices` — enrolled workstations; `token_hash`, never a token; `authorised_scenes`
- `obs_enrolment_codes` — one-time codes, `code_hash`, expiry, burn-on-use
- `obs_commands` — the per-device allow-listed command queue
- `obs_recordings` — one recording session, its times, its asset
- `obs_upload_sessions` — resumable upload state, `received_bytes`, declared `sha256`
- `vizard_projects` — one provider project, `external_project_id`, `poll_count`, usage JSONB
- `vizard_clips` — one returned clip, its asset, duration, aspect ratio, captions metadata
- `adobe_express_sessions` — design references and import/export metadata
- `adobe_brand_kits` — one editable JSONB kit per organisation
- `creative_provider_usage` — the three-valued cost ledger
- `creative_budgets` — per-organisation and per-campaign monthly ceilings
- `ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS provider TEXT` + CHECK + index

Every table carries `org_id BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id)`. Every
status column carries a CHECK over its documented vocabulary. Indexes follow the queries the
dashboard actually runs: `(org_id, created_at DESC)` for listings and partial indexes on active
states so they stay small as history grows.

---

## 7. Security summary

| Control | Where |
|---|---|
| Role floors on every route | `require_viewer/editor/admin` dependencies |
| Organisation scoping | `orgs.require_org()`, in every WHERE clause |
| OBS password never transmitted | lives in Windows Credential Manager, agent-side only |
| obs-websocket local-only | agent connects to `127.0.0.1`; refuses a non-loopback host |
| Command allow-list | CHECK constraint + server set + independent agent set |
| Device revocation | `revoked_at`, filtered on every authenticated lookup |
| Token hygiene | 32-byte secrets, `sha256` at rest, expiry, rotation on heartbeat |
| Signed media URLs | S3 presign, or HMAC grant with expiry inside the signature |
| SSRF | scheme allow-list, resolved-IP range checks, redirect cap, size cap, timeout |
| Upload validation | reuses `storage.save_stream` unchanged |
| Rate limiting | per-device command polling and per-org submission throttles |
| Idempotency | derived prefixed job keys + conditional UPDATEs + unique indexes |
| Cost limits | per-request and per-campaign ceilings, checked before the provider call |
| Audit | `auth.audit()` on enrolment, approval, revocation, submission, cancel, import |
| Redaction | new secret names added to `safe.FIRST_PARTY_SECRET_ENVS` |

---

## 8. Deployment

Unchanged topology. `growth-api` gains routes and migrations only — no new runtime dependency,
because Vizard is reached with `urllib` from the standard library exactly as `video._pexels_pick`
reaches Pexels. The media worker (`Dockerfile.worker`, `docker-compose.worker.yml`) is where the
heavy kinds run and where FFmpeg already lives; it needs no new package either.

The desktop agent is installed by the operator from `desktop_agent/obs_agent/` and depends on
`websockets` and `httpx` in its own `requirements.txt`, which is never installed into either
server image.

New environment variables are added to `.env.example` with comments, and secrets go to AWS SSM
through the existing `scripts/aws_set_secrets.sh` path rather than into a file.

---

## 9. Testing strategy

Provider adapters are pure, so `vizard.py` and `adobe_express.py` are tested without a database
or a network: configuration precedence, validation refusals, the error taxonomy mapped from every
documented status code, the three-valued cost rule, the instruction block list, and the Adobe
state machine across every combination of flags.

Orchestration is tested against the real PostgreSQL the suite already uses, with the provider
monkeypatched at the module attribute — the pattern `tests/test_media.py` uses for storage and
`tests/test_veo.py` uses for Veo. The HTTP transport is never exercised against the real vendor
in the default suite, so no paid credit is consumed; a separate, explicitly enabled smoke test
(`VIZARD_SMOKE_TEST=1` plus a spend ceiling) exists for the one-off verification that must
eventually happen against the vendor.

Integration tests walk the whole path with fakes at the two edges only (the provider HTTP call
and the storage bytes), asserting that an OBS upload becomes a library asset, that the asset
becomes a Vizard project, that a clip becomes an asset, that the asset reaches the FFmpeg
source list, that a draft built from it passes through `compliance.check`, and that publication
is impossible without an approval row.
