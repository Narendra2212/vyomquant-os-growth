# Creative Production Integrations — Requirements

Extends the existing VyomQuant Growth OS with a Creative Production Studio that connects four
creative tools to the pipeline that already exists: OBS Studio (desktop recording), Vizard AI
(automatic clipping), Adobe Express (graphic design) and Google Veo 3.1 (generated footage,
already implemented in `.kiro/specs/veo-ai-video-studio/`).

## Scope boundary

This feature adds *sources of media* and one dashboard that ties them together. It adds no
second backend, no second database, no second media library, no second approval queue and no
second publishing path. Specifically it reuses:

| Concern | Existing module | Rule |
|---|---|---|
| Durable jobs | `growth_api/app/jobs.py` | PostgreSQL queue, `@jobs.handler`, no Redis/Celery |
| Scheduling | n8n → `POST /jobs/run`, plus `app/worker.py` | n8n remains the only scheduler |
| Binary storage | `growth_api/app/storage.py` | keys are derived, never supplied |
| Media library | `growth_api/app/media.py` + `media_assets` | one library, one source of truth |
| Composition | `growth_api/app/video.py` FFmpeg stages | no second renderer |
| Compliance | `growth_api/app/compliance.py` | mandatory, never bypassed |
| Approval | `drafts` + `/approvals`, `publishing.py` | no tool publishes directly |
| Identity | `auth.py` roles, `orgs.require_org()` | org id from the session, never a parameter |
| Secret hygiene | `safe.py` redaction | no credential in a log or a page |

## 1. Creative Production Studio

1.1 A studio dashboard exists at `/admin/creative`, reachable from the existing sidebar under
the **Content** group, positioned next to the Content Studio, Veo Studio and Media Library.

1.2 The dashboard shows, for each of the four providers: connected or disconnected state,
configuration state, and the reason for any gap, naming configuration *variables* and never
values.

1.3 The dashboard shows current, completed and failed processing jobs with their campaign
association, provider, media previews where available, usage and approval state.

1.4 No page, form, log line or error message renders an API key, an OBS WebSocket password, a
device token, an OAuth token or a signed URL.

1.5 The application starts, migrates, serves `/health` and renders every existing page when all
four external services are unconfigured. Every provider is behind a feature flag that defaults
to off, and an unconfigured provider renders as unavailable with instructions rather than
failing.

1.6 `viewer` may read the studio and the spend trail. Every billable action requires `editor`.
Budget changes, device revocation and provider enable/disable require `admin`.

## 2. OBS Studio (local desktop agent)

2.1 OBS is a desktop application. Growth OS never runs OBS, never connects outbound to an
operator's machine, and never assumes a browser can reach OBS.

2.2 A separately installable Windows agent (`desktop_agent/obs_agent/`) runs on the operator's
workstation, connects to OBS over the local obs-websocket 5.x protocol, and reaches Growth OS
only through authenticated **outbound** HTTPS.

2.3 The agent registers a device, which an admin must approve before any command is issued, and
which an admin may revoke at any time. A revoked or unapproved device is refused.

2.4 Device authentication uses a short-lived bearer token derived from a one-time enrolment
code. Growth OS stores only a hash of the token. The token is revocable and expires.

2.5 The OBS WebSocket password never leaves the operator's machine and is never sent to, logged
by, or stored in Growth OS. It is held in Windows Credential Manager.

2.6 obs-websocket binds to `127.0.0.1` by default. Port 4455 is never exposed publicly. There
is no unauthenticated remote recording endpoint anywhere in the system.

2.7 Growth OS issues only operations drawn from a fixed server-side allow-list. An arbitrary
obs-websocket request name is refused by the agent even if the server sends one.

2.8 Supported operations: connect, disconnect, status, start, stop, pause, resume, list scenes,
switch to an authorised scene, read recording duration, detect a completed recording, upload it,
report upload progress.

2.9 Recording configuration (scene, resolution, FPS, format, destination, audio sources,
microphone, desktop audio, capture source) is operator-configurable. The agent never changes
OBS configuration without explicit operator confirmation.

2.10 Eight operator-selectable recording templates exist: dashboard walkthrough, Strategy
Builder demonstration, backtesting tutorial, paper trading demonstration, exchange integration
tutorial, founder presentation, webinar, product announcement. These are presets the operator
chooses, not OBS scene collections the system invents.

2.11 A completed recording is uploaded through a resumable, chunked upload that reuses the
existing storage validation (extension allow-list, magic bytes, SHA-256, size ceiling). The
existing `MEDIA_MAX_UPLOAD_BYTES` is not weakened; a separate, explicitly configured ceiling
governs recordings.

2.12 A recording is registered as a `media_assets` row in the existing library, associated with
organisation, user, campaign, recording session, device, start and end time.

2.13 The same recording cannot be uploaded twice. Duplicate detection is by content digest
within the organisation, and an interrupted upload resumes rather than restarting.

2.14 The desktop agent is never a dependency of Growth OS startup.

## 3. Vizard AI

3.1 Vizard is reached through its documented public API only
(`https://elb-api.vizard.ai/hvizard-server-front/open-api/v1/project`). No private web
application endpoint is used.

3.2 `VIZARDAI_API_KEY` is server-side only: never in frontend JavaScript, a browser request, a
log, an error message, n8n, or the repository.

3.3 API access requires a qualifying paid Vizard plan. When the key is absent or the account
lacks access, the dashboard says so accurately rather than implying the integration works.

3.4 An operator selects an existing media library video and submits it for clipping, choosing
spoken language, clip length preference, aspect ratio, subtitles, headline, silence removal and
maximum clip count, within the values the provider documents.

3.5 Vizard must be able to fetch the source. Because library media is private, the source is
exposed as a short-lived signed URL — an S3 presigned GET where S3 is the backend, otherwise an
HMAC-signed, expiring, single-asset grant route. The URL is never logged and never rendered.

3.6 Submission never happens inside a synchronous web request. It is a durable job, and status
is advanced by a submit-then-poll chain that persists the provider project id.

3.7 Processing states are at least: `draft`, `queued`, `submitted`, `processing`, `completed`,
`partially_completed`, `failed`, `cancelled`.

3.8 A billable submission cannot be duplicated by a retry, a concurrent tick or a server
restart. Guards are: a derived job idempotency key, a conditional status UPDATE on the project
row, and a unique index on the external project id.

3.9 An operator can retry, cancel, read the error, view clips, download output, reuse clips and
submit a further editing instruction.

3.10 Returned clips are downloaded through a validated path, stored via the existing storage
abstraction, and registered as `media_assets` rows. `videoUrl` expires after seven days, so
retrieval re-queries rather than caching the URL.

3.11 Tracked usage: source duration, submitted duration, submission count, clips generated,
status and provider-reported credit or minute consumption where available. A monetary cost is
recorded only where the provider supplies the data; otherwise cost renders as unknown, never as
zero.

3.12 Campaign-level budget limits are configurable and a submission that would exceed one is
refused before the provider is called.

## 4. Adobe Express

4.1 New Adobe Express Embed SDK integrations require Adobe business approval. Until approval and
credentials exist, the system must not claim the SDK is integrated.

4.2 The integration state is explicit and one of: not configured, approval required, awaiting
Adobe access, credentials configured, development mode, production approved, disconnected,
error.

4.3 A provider adapter (`growth_api/app/adobe_express.py`) and a dashboard
(`/admin/creative/adobe`) exist regardless of approval state.

4.4 Only the documented public client identifier may reach the browser. No client secret,
technical account credential or private key is ever placed in browser-visible configuration.

4.5 The currently supported Embed SDK version (v4) is targeted. SDK v1 and v2 are not used.

4.6 When approved and configured, the documented Embed SDK workflow is implemented behind a
feature flag: open Express in the host application, create and edit designs, import approved
brand assets, use campaign creative briefs, design social graphics, YouTube thumbnails,
Instagram carousels, LinkedIn graphics, posters, banners and covers, export, and import exports
into the media library. Only capabilities the approved SDK and product permissions actually
support are implemented.

4.7 Without approval the module stays visible as an unavailable integration and a manual
export/import workflow remains fully usable: a design exported from Adobe Express by hand can be
uploaded into the existing media library with campaign reference and asset metadata preserved.

4.8 A reusable brand configuration (logo variations, colours, typography, background patterns,
button styles, CTA templates, thumbnail layouts, social post templates, disclaimer placement) is
editable by an operator and references approved assets already in the media library. No official
brand asset is invented or overwritten.

4.9 The Express API is assessed separately from the Embed SDK; identical permissions are not
assumed, and only currently supported, approved operations are implemented.

## 5. Pipeline integration

5.1 OBS recordings, Veo scenes, Vizard clips, Pexels b-roll, voiceovers, uploads and Adobe
graphics are all reachable through the one media library and the one storage abstraction.

5.2 The campaign workflow is: create campaign → generate script and captions with the existing
LLM module → generate Veo footage or record with OBS → store sources → submit long-form
recordings to Vizard → import clips → compose with the existing FFmpeg pipeline when required →
edit graphics in Adobe Express when approved → save drafts and assets → submit to the existing
human approval system → publish through the existing publishing module → track analytics
through the existing system.

5.3 Every asset records organisation, creator, campaign, original source, provider, external
project id where applicable, media asset id, processing history, creation timestamp, usage and
cost metadata, and approval state.

5.4 The same media file is not duplicated unnecessarily. A clip already in the library is
referenced, not re-stored.

## 6. Asynchronous jobs

6.1 Durable job types exist for OBS command processing and recording upload finalisation,
Vizard submission, Vizard status polling, Vizard output retrieval, Adobe asset import, and
creative metadata generation. Veo polling and FFmpeg rendering reuse their existing kinds.

6.2 Every billable external task carries an idempotency key, a status, a retry policy, a
timeout, error information, a request reference, an organisation id and a requesting user id.

6.3 No job handler holds a worker beyond `JOB_LEASE_MINUTES`. Long provider work is
submit-and-poll: submit, persist the operation id, return, schedule the next check, retrieve on
completion, store, update.

6.4 A provider submission is never duplicated by a retry or a restart.

6.5 CPU- and network-heavy kinds are declared heavy so the existing worker host claims them and
the 2 GB API host does not.

## 7. Database

7.1 Schema changes are one new numbered migration, `019_creative_production.sql`. No existing
migration file is edited.

7.2 Every statement is additive and idempotent, because `migrate.run()` executes every file on
every startup.

7.3 New entities: creative sessions, OBS devices, OBS recordings, OBS upload sessions, Vizard
projects, Vizard clips, Adobe Express sessions, Adobe brand kits, creative provider usage.

7.4 No plaintext OBS password, Adobe credential or device token is stored. Tokens are stored as
salted hashes.

7.5 Foreign keys, indexes, CHECK constraints and `org_id NOT NULL` on every new table. Every
query is organisation-scoped.

7.6 Where an existing table already answers a question, it is extended rather than duplicated:
`media_assets` gains a `provider` column rather than a parallel asset table.

## 8. Creative asset library

8.1 The existing media library is extended, not replaced. Filters are added for OBS recording,
Veo footage, Vizard clip, Adobe Express graphic, FFmpeg render, Pexels footage and upload, and
for approved and unapproved assets.

8.2 The library shows preview, duration, dimensions, aspect ratio, file size, provider,
campaign, upload date, storage state, processing history and approval status.

8.3 Media access continues to go through authenticated, organisation-scoped routes. No S3 object
is made public.

## 9. Compliance and approval

9.1 Every piece of public content passes the existing `compliance.check()`. The gate is never
bypassed, weakened or skipped.

9.2 Nothing fabricates trading profits, returns, accuracy, win rates, testimonials, customer
results or product capabilities. Nothing promises guaranteed or risk-free performance. Required
crypto-risk disclaimers are preserved.

9.3 Every generated video and graphic enters a human-review state before it can be published.

9.4 No external tool publishes to a social network. Publication is only through the existing
approval and publishing modules, and every approval is auditable.

9.5 A prompt or clipping instruction that would produce a forbidden on-screen claim is refused
before the provider is called, extending the control `veo.prompt_problems()` already applies.

## 10. Security

10.1 Role-based access and organisation scoping on every route.

10.2 Secrets server-side only; device revocation; OBS WebSocket local-only; signed, expiring
media URLs; provider response validation; upload validation; rate limiting; request idempotency;
cost limits; audit logging; secret redaction.

10.3 No API key, OBS password, OAuth token, signed storage URL or service-account key is ever
logged.

10.4 An external URL is never fetched without validation. SSRF defences apply to every remote
media download: scheme allow-list, host resolution checked against private and link-local
ranges, redirect limit, response size ceiling and timeout.

## 11. Cost management

11.1 A creative usage dashboard tracks Veo generation, Vizard consumption, Adobe billable
services, voice generation, cloud storage, data transfer and FFmpeg worker compute separately.

11.2 Free usage is never claimed where the provider requires a paid subscription. A cost is
never invented where provider billing data is unavailable.

11.3 Monthly, campaign and provider usage; usage alerts; campaign budgets; maximum job spend;
and provider enable/disable controls.

11.4 A billable operation fails safely and visibly when a spending limit is exceeded.

## 12. Deployment

12.1 The lightweight production API host runs neither OBS, nor heavy editing, nor FFmpeg. OBS is
local to the operator. Vizard is external. Adobe Express is embedded or external. Veo is Google
Cloud. FFmpeg stays on the separate media worker.

12.2 Heavy media tooling is not installed on the API host to make tests pass.

12.3 Deployment is application-only where possible. Terraform is reviewed, never auto-approved
merely to ship application code.

12.4 Before any production deployment: PostgreSQL is backed up, the backup is verified
non-empty, it is preserved in protected S3 storage, the deployed release is recorded, volumes
and media are preserved, and rollback information is written down. If backup verification or
deployment safety cannot be established, deployment stops and the blocker is reported.

12.5 No destructive command is used: no `docker compose down -v`, no database reset, no volume
deletion, no bucket deletion, no infrastructure replacement, no application-directory wipe.

## 13. Testing

13.1 Automated tests live in the existing `tests/` directory and use mocked external services.
No paid API credit is spent by the default suite.

13.2 Real provider smoke tests are separately enabled and bounded by explicit spending limits.

13.3 Coverage includes, at minimum, the OBS, Vizard, Adobe Express and integrated-pipeline cases
enumerated in the task brief: agent registration, invalid token, revocation, OBS offline and
online, invalid password, local-only binding, start, stop, scene switch, metadata, upload
validation, duplicate prevention, large-file recovery; Vizard missing key, invalid request,
success, duplicate, processing, completed, provider failure, timeout, rate limit, download,
asset registration, usage tracking, retry recovery; Adobe disabled flag, approval-required,
missing client id, approved configuration, SDK not loaded, import failure, export metadata,
manual fallback, unauthorised access; and end-to-end OBS → library → Vizard → library → FFmpeg →
compliance → approval → publishing, with organisation isolation, role permissions, job
idempotency, migration idempotency and existing-pipeline regression.

13.4 The complete existing suite runs and no existing test is weakened.
