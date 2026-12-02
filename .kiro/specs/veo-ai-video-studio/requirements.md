# Veo AI Video Studio: requirements

Google Veo 3.1 video generation, integrated into the existing Growth OS. This feature **extends**
the application: it adds no second FastAPI service, no second job queue, no second content
management system, no second media library, no second approval workflow and no second FFmpeg
implementation.

## Context, and what it constrains

Facts about the deployment that these requirements are written against, each verified rather than
assumed:

| Fact | Consequence for this feature |
| --- | --- |
| Veo 3.1 is served from `us-central1` only | Prompts and clips leave `ap-south-1`. Must be stated to the operator, not buried. |
| Veo 3.1 clip lengths are 4, 6 or 8 seconds | A fourth value is refused locally, not by the provider after a job has been queued. |
| Max 4 outputs per prompt | That is takes of one prompt, not storyboard scenes. Conflating them bills 4x for one scene. |
| Reference-image-to-video supports 8 seconds only | A reference image on a 6-second scene is refused, never silently re-timed. |
| The Veo API returns no per-request price | "Actual cost" cannot be derived. Only an invoice is a bill. |
| `jobs.LEASE_MINUTES` is 15; a generation can take 30 | No handler may poll in a loop. |
| The live API host is 2 GB / 2 vCPU with 7 containers | No FFmpeg there. A worker is a separate host. |
| The live stack publishes no PostgreSQL port | A second host cannot simply connect. This is an operator decision. |

## 1. Provider adapter

- **1.1** A dedicated adapter at `growth_api/app/veo.py` holds all provider knowledge. It imports
  no database, no FastAPI dependency and no template, so every rule in it is testable without a
  schema.
- **1.2** Both GA models are supported and named by stable identifier: `veo-3.1-fast-generate-001`
  and `veo-3.1-generate-001`. No preview identifier is used. A configured identifier that is not
  one this adapter was written against is reported, not silently accepted.
- **1.3** Text-to-video and image-to-video (reference first frame) are both supported.
- **1.4** Resolution (`720p`, `1080p`), aspect ratio (`16:9`, `9:16`) and clip duration (`4`, `6`,
  `8`) are configurable per scene and validated against 1.2's documented limits.
- **1.5** Submission returns without waiting. Status polling is a separate call that takes only a
  persisted operation name, so it works in a process that holds nothing from the submission.
- **1.6** The generated MP4 is retrievable whether the provider returned bytes inline or wrote to
  Cloud Storage.
- **1.7** Cancellation is best-effort and says so. It never implies a charge was avoided.
- **1.8** An operation exceeding `VEO_OPERATION_TIMEOUT_SECONDS` is failed and **not**
  resubmitted: it may already have been billed.
- **1.9** Rate limits and quota exhaustion are a distinct, retryable error. Backoff is the job
  queue's existing exponential backoff, not a fixed sleep.
- **1.10** Provider errors are classified into retryable and non-retryable types. A safety
  refusal, an invalid request and a missing credential are never retried.
- **1.11** Provider error text is read to classify and then discarded. Only the exception type
  name survives into any message, so a provider error body cannot carry a token, a signed URL or
  a project identifier into a log line or an admin page.
- **1.12** Cost is estimated from configurable per-second rates. With no rate configured the
  estimate is **unknown**, never zero.
- **1.13** Model availability, credentials, project, region and pricing are each reported as a
  separate probe with an explanation naming configuration *variables* and never values.

## 2. Configuration and credentials

- **2.1** `VEO_ENABLED` defaults to `false`. Nothing billable runs while it is false.
- **2.2** Every documented variable has a placeholder in `.env.example` above the generated
  connector marker, so `scripts/sync_env_example.py --check` stays in sync.
- **2.3** Authentication is Application Default Credentials. There is **no credential environment
  variable and no API key**, because Vertex AI does not use one.
- **2.4** No service-account JSON file is committed, placed in `.env.example`, printed, logged or
  returned through any response.
- **2.5** Workload Identity Federation or an attached service account is preferred over a key
  file, because there is then no file to leak.
- **2.6** The required Google Cloud role is least-privilege: `roles/aiplatform.user`, plus
  `roles/storage.objectViewer` on the output bucket only when `VEO_OUTPUT_GCS_URI` is set.
- **2.7** Cost rates are configurable and ship empty. A stale hardcoded rate rendering a
  confident wrong number is worse than an honest unknown.
- **2.8** A region that does not serve Veo is reported as not ready, before a request is queued.

## 3. Video Studio dashboard

- **3.1** The module lives at `/admin/veo` and reuses the existing authentication, role
  dependencies, server-rendered UI and sidebar conventions. No new frontend stack.
- **3.2** A navigation entry is added in `nav.py` under the existing **Content** group, ordered so
  that no entry any role already saw moves relative to any other.
- **3.3** Provider status shows: enabled, project configured, credentials resolved, model
  availability, region, generation worker availability, rendering capability, last successful
  generation, current queue, and recent failures. No credential value is shown.
- **3.4** The generation form takes: video project, title, topic, objective, audience, target
  platforms, model tier, aspect ratio, duration, scene count, resolution, visual style, scene
  instructions, optional reference image and optional negative prompt.
- **3.5** A cost estimate is shown **before** the operator queues generation, and queuing is a
  separate action from planning: an estimate nobody read is not a cost control.
- **3.6** Scene management shows per scene: index, prompt, model, duration, status, preview link,
  storage status, estimated cost, error detail, retry and cancel.
- **3.7** One scene can be regenerated, with an edited prompt, without regenerating the campaign.
- **3.8** The generated media view shows preview, duration, aspect ratio, resolution, model, date,
  campaign association, storage location and approval status — through the existing media library,
  not a parallel one.
- **3.9** History is filterable by campaign, status, model, date and estimated spend.
- **3.10** Every page renders correctly with Veo disabled, with no credentials, and with no rows.
- **3.11** The dashboard states plainly when rendering capability is unavailable on the host.
- **3.12** The dashboard states that Veo produces cinematic footage only, and that product UI,
  text, logos, figures, disclaimers and CTAs are overlaid during rendering.

## 4. Multi-scene campaign generation

- **4.1** A campaign is decomposed into a storyboard before any generation begins.
- **4.2** Scene prompts are generated individually, through the existing `llm.py` and the existing
  `product_facts.json` brand brief. No second LLM configuration.
- **4.3** Veo is used for cinematic footage. Product demonstration beats are filled from real
  screen recordings in the existing media library.
- **4.4** A prompt asking Veo to invent any of the following is **refused before submission**:
  product interface or screenshots, readable text, logos or captions, account balances or
  portfolio values, profit or loss figures, win rates, returns, ROI, backtest results,
  performance chart shapes, customer testimonials, or fake exchange interfaces.
- **4.5** 4.4 is enforced deterministically by pattern, in the same spirit as `compliance.py`. A
  model deciding what is compliant is a model that can be talked out of it.
- **4.6** Text, logos, captions, product UI, disclaimers and CTAs are overlaid during the existing
  render process.
- **4.7** Campaigns support multiple scenes, per-scene retry, scene ordering, scene replacement,
  asset reuse, landscape and portrait, and a campaign-level generation budget.
- **4.8** The provider limit on outputs per request is respected and is never confused with the
  storyboard scene count.

## 5. Long-running job management

- **5.1** The existing PostgreSQL `jobs` queue is used. No Redis and no Celery.
- **5.2** No handler holds a job lease in a synchronous polling loop.
- **5.3** The flow is: submit → persist operation id → mark processing → schedule a later check →
  poll → retrieve → store through the existing storage abstraction → register in `media_assets` →
  mark ready → update the campaign → record cost and usage.
- **5.4** Idempotency keys are **derived, never random**, so a repeated worker tick re-derives the
  key it already used and enqueues nothing.
- **5.5** A conditional `UPDATE ... WHERE status = 'queued'` is the claim, so two workers racing
  past 5.4 cannot both submit one scene.
- **5.6** A unique index makes one scene index per pack unique in the schema.
- **5.7** Retry policy, exponential backoff and maximum attempts come from the existing queue.
- **5.8** A scene stranded mid-submission by a dead worker is **failed with the possible charge
  stated**, never requeued. Requeueing would pay twice for one clip.
- **5.9** Scene cancellation and campaign cancellation both stop queued jobs.
- **5.10** Job status is visible on the existing `/admin/jobs` page and on the campaign page.
- **5.11** Every generation request is traceable to campaign, scene, requesting user and
  organisation. A pack has a non-null requester.
- **5.12** No unauthenticated request can create a billable job. Every route carries a role
  dependency.

## 6. Database and cost tracking

- **6.1** The next numbered migration is added. No previously applied file is altered.
- **6.2** The migration is additive and idempotent, because `migrate.py` reapplies every file on
  startup.
- **6.3** Tables for scene packs, individual scenes and an append-only usage trail, with
  organisation scoping, foreign keys, indexes and check constraints.
- **6.4** An estimated cost is never written to an actual-cost column.
- **6.5** The cost dashboard distinguishes: estimated, provider-reported, invoice-confirmed,
  failed generations and completed generations.
- **6.6** Spend on generations that produced nothing is visible, not netted out.
- **6.7** Scenes with no configured rate are counted and reported separately, so an estimate of
  `$0.00` cannot read as "this was free".
- **6.8** A campaign budget and a maximum spend per request are both enforced before the provider
  is called.

## 7. Storage and media library

- **7.1** `storage.py` and the existing `media_assets` table are reused. No direct S3 calls are
  added.
- **7.2** Each generated video is retrieved securely, validated, SHA-256'd, stored through the
  abstraction, and registered as a `media_assets` row associated with its project and scene.
- **7.3** Dimensions, duration and MIME are probed and stored where available; a host without
  `ffprobe` stores the clip with null metadata rather than losing the clip.
- **7.4** No publicly readable storage URL is created. Access uses the existing secure media
  routes.
- **7.5** When Cloud Storage is a temporary output destination, retrieval is authenticated and the
  object is transferred into the existing S3 media storage. Cloud Storage is a transfer buffer,
  never a second library.
- **7.6** The media library has one source of truth.

## 8. FFmpeg composition

- **8.1** The existing `video.py` rendering is extended. No second FFmpeg implementation.
- **8.2** Veo scene sequencing, existing Pexels b-roll, mixed footage, real product recordings,
  existing voiceover, subtitles, branding, transitions, music, CTA overlays, landscape, vertical,
  thumbnail and final MP4 are all supported by the existing render path.
- **8.3** The visual source is selectable per project: `veo`, `pexels` or `mixed`.
- **8.4** Approved assets are reused rather than regenerated.
- **8.5** Rendering and other resource-intensive media processing stay off the API host.
- **8.6** A separately sized worker deployment is provided, with documented resource requirements,
  because one is not currently deployed.
- **8.7** The dashboard shows when rendering capability is unavailable.

## 9. Voice, music and branding

- **9.1** The existing `edge-tts` voice generation and render path are preserved unchanged.
- **9.2** The provider adapter boundary allows ElevenLabs to be added later without rewriting the
  pipeline. ElevenLabs is not mandatory and is not added here.
- **9.3** Narration, voice, language, rate, music, volume, subtitle style, logo placement, brand
  colours and CTA templates remain configurable through the existing variables.
- **9.4** Only properly licensed music, sound and voice assets are used.

## 10. Compliance and human approval

- **10.1** The existing compliance gate is mandatory and is never bypassed, weakened or skipped.
- **10.2** All public copy, captions, titles, descriptions and CTAs are evaluated by the existing
  rules in `compliance.py`.
- **10.3** No claim is created about guaranteed profits, guaranteed returns, risk-free trading,
  guaranteed accuracy, win rates, fabricated statistics, fabricated testimonials, financial
  freedom or investment guarantees — in text **or in generated footage**, which is what 4.4 adds
  that the text gate structurally cannot see.
- **10.4** Required crypto-risk disclaimers are preserved.
- **10.5** Generated videos enter a draft/review state. There is no automatic publishing path from
  this feature at all.
- **10.6** The workflow is: campaign creation → script generation → compliance check → scene
  generation → composition → preview → human approval → existing publishing workflow → analytics.
- **10.7** Publishing reuses `publishing.create_item` and the existing approval authorisation
  rules, including the second-reviewer policy.
- **10.8** Approval decisions are auditable through the existing `social_approvals` and
  `audit_log` tables.

## 11. Access control

- **11.1** Reading status, scenes and spend requires `viewer`.
- **11.2** Every billable action requires `editor`.
- **11.3** Changing a spending ceiling requires `admin`, because raising a ceiling is a different
  decision from working inside it.
- **11.4** Organisation scoping comes from the signed-in user's row, never from a request
  parameter.
- **11.5** No scene, pack, clip or cost figure is readable across organisations.

## 12. Monitoring and deployment

- **12.1** Provider readiness, queue depth and recent failures are visible without a provider
  call, so the dashboard cannot be slow because Google is.
- **12.2** The API and the dashboard start safely with Veo disabled and with the SDK absent.
- **12.3** The worker is deployable independently, and the deploy order that avoids a silent
  outage is documented.
- **12.4** Generation is enabled only once the worker and credentials are ready.

## 13. Testing

- **13.1** Automated tests use mocked provider operations. The suite can never reach the real
  provider, because a suite that could can produce an invoice.
- **13.2** A real provider smoke test is separate, explicitly enabled, spend-capped, and never
  runs during deployment or in the normal suite.
- **13.3** Existing tests are not weakened. Genuine regressions are fixed.
- **13.4** Migration idempotency, repository hygiene and the deployment boundary remain asserted.
