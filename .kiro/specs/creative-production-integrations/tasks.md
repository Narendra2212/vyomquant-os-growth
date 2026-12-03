# Creative Production Integrations — Tasks

Each task names the files it touches and the requirements it satisfies. Tasks are ordered so
that every task leaves the repository in a state where the full test suite can run.

## 1. Schema

- [x] 1.1 Write `growth_api/app/sql/019_creative_production.sql`: creative sessions, OBS devices,
  enrolment codes, commands, recordings, upload sessions, Vizard projects and clips, Adobe
  sessions and brand kits, provider usage, budgets. Additive and idempotent throughout.
  _R7.1–7.6_
- [x] 1.2 Add `media_assets.provider` with a CHECK over the closed provider vocabulary and a
  partial index, via `ADD COLUMN IF NOT EXISTS` in the same file. No existing file edited.
  _R7.6, R8.1_
- [x] 1.3 Verify double application with `scripts/check_migrations.py` and the existing
  `test_prop_migrations_idempotent` property. _R7.2, R13.3_

## 2. Storage and media library extensions

- [x] 2.1 `storage.py`: add `.mkv` → `video/x-matroska` to `ALLOWED_TYPES` and its EBML magic
  signature to `_MAGIC`, so an OBS recording validates rather than being rejected. _R2.11, D1.6_
- [x] 2.2 `storage.py`: add `signed_url(key, expires_in)` returning an S3 presigned GET when the
  S3 backend is configured, and `None` with a reason otherwise. Never logged. _R3.5, R10.2_
- [x] 2.3 `media.py`: accept an optional `provider` filter in `list_assets` from the closed set,
  and render the provider column and filter control in the library. _R8.1, R8.2_
- [x] 2.4 `media.py`: add the HMAC-signed, expiring, single-asset grant route used when S3
  presigning is unavailable, with constant-time comparison and an audit row. _R3.5, R10.2_

## 3. Vizard provider adapter

- [x] 3.1 `growth_api/app/vizard.py`: configuration readers, feature flag defaulting to off,
  capability probes reporting rather than raising. _R3.2, R3.3, R1.5_
- [x] 3.2 Provider constants transcribed from the current API reference: base URL, endpoints,
  `videoType`, `preferLength`, `ratioOfClip`, switches, status codes. _R3.1, R3.4_
- [x] 3.3 Error taxonomy with `retryable` on the type, mapping every documented status code.
  _R3.1, R6.2_
- [x] 3.4 `validate()` building a frozen `ClipRequest`, refusing locally what the provider would
  refuse remotely plus the instruction block list and the cost cap. _R3.4, R9.5, R3.12_
- [x] 3.5 `submit()`, `poll()` and response parsing over `urllib`, with no new dependency.
  _R3.6, D8_
- [x] 3.6 `instruction_problems()` reusing `veo.PROMPT_BLOCK_PATTERNS` against keyword and
  headline fields. _R9.5_
- [x] 3.7 Three-valued cost: `estimate_cost_usd()` returns `None` when no rate is configured,
  never zero. _R3.11, R11.2_

## 4. Adobe Express provider adapter

- [x] 4.1 `growth_api/app/adobe_express.py`: the eight-state `integration_state()` machine.
  _R4.2_
- [x] 4.2 `public_config()` as a closed dict exposing only the public client id and SDK origin.
  _R4.4_
- [x] 4.3 Separate `embed_sdk_status()` and `express_api_status()` probes. _R4.9_
- [x] 4.4 `DEFAULT_BRAND_KIT` skeleton with nine sections, no invented assets or colours.
  _R4.8_
- [x] 4.5 Design-kind vocabulary and export validation for the manual import path. _R4.7_

## 5. OBS device, command and upload surface

- [x] 5.1 `growth_api/app/obsdevice.py`: enrolment code minting, redemption, device approval and
  revocation, with token digests at rest. _R2.3, R2.4, R7.4_
- [x] 5.2 Bearer-token authentication dependency filtering on approval and revocation, with
  rotation on heartbeat. _R2.4, R10.2_
- [x] 5.3 `ALLOWED_OPERATIONS` and the command queue: enqueue, claim, result, expire. _R2.7,
  R2.8, D1.3_
- [x] 5.4 Scene switching constrained to `authorised_scenes`. _R2.7, R2.9_
- [x] 5.5 Resumable upload session: create (with duplicate short-circuit), ordered idempotent
  chunk append, complete through `storage.save_path` with the separate OBS ceiling. _R2.11,
  R2.13_
- [x] 5.6 `RECORDING_TEMPLATES`: the eight operator-selectable presets. _R2.10_
- [x] 5.7 `obs_sweep` job: expire commands, mark devices offline, remove abandoned staging
  files. _R6.1_

## 6. Creative Production Studio

- [x] 6.1 `growth_api/app/creative.py`: `/admin/creative` overview with all nine sections and
  per-provider readiness. _R1.1, R1.2, R1.3_
- [x] 6.2 Vizard submission form, project list, detail, retry, cancel. _R3.4, R3.9_
- [x] 6.3 `/admin/creative/adobe` dashboard and the manual import workflow. _R4.3, R4.7_
- [x] 6.4 `/admin/creative/obs` device management, templates and recording history. _R2.3, R2.10_
- [x] 6.5 `/admin/creative/usage` cost dashboard, per provider, campaign and month, with
  unknown-not-zero rendering and budget controls. _R11.1–11.4_
- [x] 6.6 Job handlers: `vizard_submit`, `vizard_poll`, `vizard_fetch`, `vizard_sweep`,
  `adobe_asset_import`, `creative_usage_rollup`. _R6.1–6.5_
- [x] 6.7 SSRF-guarded `_download_to()` used by every remote fetch in this feature. _R10.4_
- [x] 6.8 `ready_clips_for_project()` for the FFmpeg source list. _R5.1, D4.3_

## 7. Wiring

- [x] 7.1 `jobs.py`: add `creative` and `obsdevice` to `_HANDLER_MODULES`; add the new heavy
  kinds to `HEAVY_KINDS`. _R6.1, R6.5_
- [x] 7.2 `main.py`: include the two new routers. _R1.1_
- [x] 7.3 `nav.py`: one `Content` group entry for the Creative studio, ordered so no existing
  entry moves relative to another. _R1.1_
- [x] 7.4 `video.py`: widen `_visual_source` to `creative` and include creative clips in
  `mixed`. _R5.1, D4.3_
- [x] 7.5 `safe.py`: add the new secret variable names so the log filter scrubs them. _R10.3_
- [x] 7.6 `.env.example`: document every new variable with its default and its consequence.
  _R1.5, D8_

## 8. Desktop agent

- [x] 8.1 `desktop_agent/obs_agent/obs_client.py`: obs-websocket 5.x client — hello/identify
  handshake, SHA-256 + base64 authentication string, request/response correlation, loopback-only
  host check. _R2.2, R2.6_
- [x] 8.2 `desktop_agent/obs_agent/config.py`: Windows Credential Manager storage for the OBS
  password and the device token, with a file fallback that warns. _R2.5_
- [x] 8.3 `desktop_agent/obs_agent/agent.py`: enrolment, heartbeat, command polling, the
  independent operation allow-list, recording detection, chunked resumable upload with progress.
  _R2.2, R2.7, R2.8, R2.11_
- [x] 8.4 `desktop_agent/obs_agent/README.md` and `requirements.txt`: install and operate on
  Windows, with the security rules stated. _R2.1, R2.14_
- [x] 8.5 Certificate validation on by default; refuse plain HTTP to a non-loopback host. _R2.2_

## 9. Tests

- [x] 9.1 `tests/test_vizard.py`: adapter unit tests — configuration, validation, every status
  code, cost three-valued, instruction block list. _R13.3_
- [x] 9.2 `tests/test_vizard.py`: orchestration — missing key, successful submission, duplicate
  submission, processing, completed, provider failure, timeout, rate limit, download, asset
  registration, usage tracking, retry recovery, budget refusal. _R13.3_
- [x] 9.3 `tests/test_obs_agent.py`: registration, invalid token, revocation, unapproved device,
  command allow-list, scene authorisation, upload validation, duplicate prevention, resumption,
  digest mismatch, organisation isolation. _R13.3_
- [x] 9.4 `tests/test_adobe_express.py`: every integration state, disabled flag, missing client
  id, public config contains no secret, manual import, unauthorised access. _R13.3_
- [x] 9.5 `tests/test_creative_pipeline.py`: OBS → library → Vizard → library → FFmpeg source
  list → compliance → approval → publishing, plus organisation isolation, role permissions, job
  idempotency and existing-pipeline regression. _R13.3, R13.4_
- [x] 9.6 Extend `tests/test_jobs_notify.py`'s handler-wiring assertion with the new kinds.
  _R6.1_
- [x] 9.7 Repair the two `tests/test_jobs_notify.py` stubs left stale by the in-flight Veo change
  (`jobs.claim` gained `kinds`/`exclude_kinds`). Not a weakening: the stub signature is updated to
  match the function it replaces. _R13.4_

## 10. Verification

- [x] 10.1 Run the complete suite. 1,899 tests pass, 1 xfailed, 1 skipped, 0 failures, in seven
  sequential groups against one PostgreSQL 16 database. _R13.4_
- [x] 10.2 Audit the live AWS deployment from outside the host, to the limit of the available
  credential. Found: `i-0e56f710bca007605` (`vyomquant-growth`), `t4g.medium`, arm64,
  `ap-south-1c`, one encrypted 30 GB gp3 volume, IMDSv2 required, SSM agent online,
  `https://growth.vyomquant.in/health` returning 200. The deployed release is **substantially
  older than HEAD**: `/admin/jobs`, `/admin/tasks`, `/admin/publishing`, `/admin/media` and
  `/admin/veo` all answer 404, so it predates migration 012. _R12.1_
- [ ] 10.3 Back up PostgreSQL, verify the dump is non-empty, preserve it in protected S3, and
  record rollback information. **Blocked**: the available credential
  (`iam::273709947018:user/github-actions`) is denied `ssm:SendCommand`, `ssm:DescribeParameters`
  and `s3:ListAllMyBuckets`. There is no SSH path by policy. No command can be run on the host,
  so no backup can be taken or verified. _R12.4_
- [ ] 10.4 Deploy application-only, apply migrations, verify `/health`, every dashboard module,
  background jobs and media storage. **Blocked** by 10.3: requirement 12.4 forbids deploying
  before a verified backup exists, and the same permission gap prevents both. _R12.3, R12.4_
- [ ] 10.5 Provider smoke tests, only with credentials and an explicit budget. **Blocked**: no
  `VIZARDAI_API_KEY`, no Adobe credentials or approval, and no Google Cloud credentials are
  configured in this environment. _R13.2_

Tasks 10.3–10.5 are gated on production access and vendor credentials. The completion report
states the exact blocker and the exact command sequence to run once each is available.

## 11. Follow-up after the completeness audit

The first pass left a set of things that were built but unreachable, computed but never shown, or
in a vocabulary with nothing writing them. An audit against the original requirements found them;
this section records what was closed and, where something was deliberately not built, why.

### Reachability

- [x] 11.1 `growth_api/app/videostudio.py`: the `/admin/video` router. `video.py` had seven
  working stages, no `APIRouter`, no entry in `main.py`, and `create_project()` with zero
  callers -- so a `video_projects` row, which is what this application calls a campaign, could
  only be created by hand in SQL. That dead-ended the campaign pickers in the creative and Veo
  studios and made `ready_clips_for_project` unreachable. Split from `video.py` the way
  `veostudio.py` is split from `veo.py`. _R1.1, R9.9_
- [x] 11.2 FFmpeg composer at `/admin/creative/composer`: per campaign, the footage attached to
  it in cut order, the visual source, and what would stop it rendering. The ordering rule is
  stated on the page because it is an editorial decision somebody should be able to disagree
  with. Blockers are re-checked on the POST, not only rendered, because a stale tab is the
  normal way that request arrives. _R2.6_
- [x] 11.3 Clip to reviewable draft via `publishing.create_item`. The chain stopped one step
  short of publishing and this module named the destination in a docstring without calling it.
  Copy comes from the provider's own headline and transcript, so it costs nothing per clip, and
  it lands as `preparing` behind the approval gate with the provenance on the approval trail.
  One draft per clip, enforced by a unique index as well as a check. _R4.2, R10.1_

### Provenance and cost

- [x] 11.4 `provider` stamped by every writer. Three of seven left it NULL, so "Uploaded",
  "Veo footage" and "FFmpeg renders" each matched nothing -- a filter that returns an empty list
  reads as "there are none" rather than "this is broken". _R8.3_
- [x] 11.5 `creative_usage_all` (migration 020) unions `veo_usage_events` into the cost
  dashboard. The most expensive provider contributed nothing to the page whose job is to say
  what things cost, and `month_to_date_estimate` read the bare table too -- so a Veo budget
  could never be reached. _R11.1, R11.4_
- [x] 11.6 Voice and transfer recorded. Both were in the ledger vocabulary with no writer. Both
  record NULL rather than 0 when no rate is configured: edge-tts genuinely is free, bandwidth is
  merely unmetered here, and one default cannot be honest about both. _R11.2_
- [x] 11.7 Budget alerts notified, not just displayed. An operator who did not open the usage
  page learned about an overrun when the refusals started. Deduped per org, provider, campaign,
  month and side of the ceiling; admins and owners only. _R11.5_

### Operator surfaces

- [x] 11.8 Approval state as a column as well as a filter, from one SQL fragment so the two
  cannot drift. Three states, because "no draft" needs copy written and "in review" needs a
  reviewer. _R8.4_
- [x] 11.9 Inline previews: lazy thumbnails for images in the listing, a real player on the
  detail page. Deliberately not forty `<video>` elements in a forty-row listing, which on S3 is
  forty signed range requests to draw a table. _R8.5_
- [x] 11.10 Upload progress rendered. `received_bytes` was written per chunk and read by
  nobody, and twenty minutes of apparent silence is indistinguishable from a stuck agent. _R2.8_
- [x] 11.11 Vizard `templateId` reachable from the form. It was supported by the adapter and
  hardcoded to `None` at the route, so configured branding could not be asked for. _R3.6_
- [x] 11.12 "Already clipped" reminder before the submit form. Shown, not enforced: re-clipping
  with a different aspect ratio or template is legitimate. _R3.9_

### Controls

- [x] 11.13 Per-organisation throttle: concurrency and a rolling daily count. A budget cannot
  catch a loop that spends the month's figure in a minute, because no ceiling has been reached
  when it fires; a concurrency limit cannot catch a scheduler that never exceeds it. Refused
  with 429, before any insert. _R11.6_
- [x] 11.14 `apply_template`: the one operation that changes an OBS setting. Preset-only (the
  geometry is resolved server-side and submitted values are dropped), `admin` with a typed
  confirmation on its own route, bounded again by the agent, refused while recording, and
  reversible from its own result. Container and audio stay advisory, because they live in the
  operator's profile under device names this application would have to guess at. _R2.9, R2.10_
- [x] 11.15 Free local clipping as a second provider behind the existing seam
  (`growth_api/app/localclip.py`, migration 024). `vizard_projects.provider` already existed
  with a default and no CHECK, so no parallel tables were needed. Worker-only, off by default.
- [x] 11.16 Vizard smoke test, skipped by default and refusing to run without a spend cap. The
  only test in this repository that can spend money. _R13.2_

### Deliberately not built

- [ ] 11.17 Vizard **editing mode**. `vizard_projects.mode` admits `'editing'` and nothing
  implements it. **Not built on purpose:** the API reference this adapter was written against
  documents the clipping endpoints only. Implementing an editing flow would mean inventing a
  request shape, a status vocabulary and a result contract for a provider mode nobody here has
  seen, and shipping that as working code is worse than leaving a column unused. It needs the
  provider's editing documentation, or an account to observe, first.
- [ ] 11.18 Vizard **webhooks**. The chain polls, which works and is tested. A webhook endpoint
  would be a public route this application maintains for a callback nobody has confirmed the
  provider makes. **Not built on purpose:** polling is not a placeholder here, it is the
  mechanism the documented API offers, and an unused receiver is an attack surface rather than a
  feature. If the provider documents webhooks, the poll job is the thing to replace.

### Still outstanding, and not this feature's to fix

- [ ] 11.19 **No media worker is deployed.** `docker-compose.lean.yml` runs postgres, the API,
  Caddy, backup, listmonk and uptime-kuma. `media-worker` exists only in
  `docker-compose.worker.yml`, which is not deployed, and FFmpeg is absent from the API image by
  design. So in production nothing can currently run `media_probe`, `media_build_variant`, the
  Veo store step, `creative_remux`, `localclip_run` or the render stage. Every one of those
  queues and waits. `/admin/video` and the composer both say so, measured from the queue rather
  than read from configuration, which is the best this feature can do about it from inside the
  application. _R12.3_
