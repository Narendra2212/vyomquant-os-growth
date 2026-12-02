# Veo AI Video Studio: design

## 1. How this sits in the existing architecture

Nothing in the existing architecture is replaced. Two modules are added and five existing ones
gain a small, additive edit.

```
n8n (the only scheduler)
  │  POST /jobs/run  every 15 min
  ▼
growth-api (FastAPI, 2 GB host)            media worker (separate host, NEW)
  ├── veostudio.py  /admin/veo  ◄── NEW    └── worker.py  loop: jobs.tick(kinds=HEAVY)  NEW
  ├── studio.py     /admin/studio                 │
  ├── media.py      /admin/media                  ├── veo.py       provider adapter   NEW
  ├── publishing.py /admin/publishing             ├── video.py     FFmpeg (existing)
  ├── video.py      pipeline stages               └── storage.py   S3 (existing)
  ├── jobs.py       PostgreSQL queue
  └── compliance.py the gate
       │
       ▼
  PostgreSQL ── veo_scene_packs, veo_scenes, veo_usage_events  (018, NEW)
             └─ media_assets, video_projects, jobs, social_* (existing, untouched)
```

### Why two new modules and not one

The brief names `growth_api/app/veo.py` as the adapter. It is exactly that and nothing more: no
database handle, no FastAPI dependency, no HTML. `veostudio.py` holds the rows, the job handlers
and the dashboard.

That is the split `storage.py` / `media.py` already makes, and it buys the same two things. Every
provider rule — duration validation, the prompt block list, cost arithmetic, error
classification — is testable with no schema and no session. Every orchestration rule — the claim,
the idempotency key, the roll-up, the budget — is testable with no provider. A single 1,500-line
module mixing an HTTP client, a state machine and markup would make both halves reachable only
through the other.

### Changes to existing modules, and why each is minimal

| File | Change | Why it is safe |
| --- | --- | --- |
| `jobs.py` | `HEAVY_KINDS`, `_exclusions()`, optional `kinds`/`exclude_kinds` on `claim`/`tick` | Both default to `None`, so every existing caller behaves identically. Opt-in per process. |
| `main.py` | import + `include_router(veostudio.router)` | One line each, matching 17 existing routers. |
| `nav.py` | one `PageEntry` in the Content group at `order_hint` 12 | Between studio (10) and media (15), so nothing a role already saw moves. |
| `video.py` | `_broll` consults Veo clips; `_veo_clips`, `_visual_source` added | The render path is untouched: a Veo clip and a Pexels clip are the same dict. |
| `requirements-worker.txt` | `google-genai`, `google-cloud-storage` | Worker only. The API image is unchanged. |

`compliance.py`, `studio.py`, `publishing.py`, `storage.py`, `media.py`, `auth.py`, `orgs.py`,
`db.py`, `migrate.py` and every existing SQL file are **unmodified**.

## 2. Provider adapter

### Verified contract

Transcribed from the Veo 3.1 model pages, not inferred:

```
POST https://{LOC}-aiplatform.googleapis.com/v1/projects/{P}/locations/{LOC}
     /publishers/google/models/{MODEL}:predictLongRunning
  → {"name": "projects/.../operations/{id}"}
POST .../{MODEL}:fetchPredictOperation   {"operationName": "..."}
  → {"done": true, "response": {"videos": [{"gcsUri": "...", "mimeType": "video/mp4"}],
                                "raiMediaFilteredCount": 0}}
```

Reached through the official SDK: `client.models.generate_videos(...)` returns an operation;
`client.operations.get(handle)` advances it.

| Constant | Value | Why it is enforced locally |
| --- | --- | --- |
| `DURATIONS` | 4, 6, 8 | A fifth value costs a queued job, a claim, an attempt and a backoff before the provider says no. |
| `REFERENCE_IMAGE_DURATION` | 8 | Refused rather than re-timed: the duration is what the cost estimate was approved against. |
| `ASPECT_RATIOS` | 16:9, 9:16 | There is no 1:1. |
| `RESOLUTIONS` | 720p, 1080p | 4K is standard-model-only; a tier-dependent list buys little. |
| `MAX_OUTPUTS_PER_REQUEST` | 4 | **Takes of one prompt, not scenes.** |
| `SUPPORTED_REGIONS` | us-central1 | Not `ap-south-1`. Reported, with the data-residency consequence in words. |
| `OUTPUT_FPS` | 24 | `video.FPS` is 30; the existing filter chain normalises, which is why mixing works. |

### Error taxonomy

The retry decision lives in the type, not in a string a handler matches on, because the two
outcomes are different kinds of thing.

| Type | `retryable` | Scene becomes | Reasoning |
| --- | --- | --- | --- |
| `VeoRateLimited` | yes | `queued` | Exactly what the queue's exponential backoff is for. |
| `VeoProviderError` | yes | `queued` | Transport or unclassified; may clear. |
| `VeoNotConfigured` | no | `blocked` | Five retries cannot install a credential. |
| `VeoDependencyMissing` | no | `blocked` | Needs a deployment change. |
| `VeoRequestInvalid` | no | `blocked` | Will fail identically every time. |
| `VeoRefused` | no | `blocked` | A safety filter refuses the same prompt the same way; retrying spends quota to learn nothing. |
| `VeoTimeout` | no | `failed` | **Not retried**: the operation may still be running and still be charged. |

`_classify` reads the provider's message to choose a type and then **discards it**. Only the
exception's type name survives into the message this module produces. That is the same bargain
`safe.safe_detail` makes, and it closes the channel by which a provider error body carrying a
signed URL or a project identifier reaches a log line or an admin page.

### Prompt safety: the gate the text gate cannot be

`compliance.check()` governs what a viewer *reads*. It cannot govern what a generative model
*draws*. A prompt reading "a trading dashboard showing an 87% win rate" produces a fabricated
performance claim rendered as footage, inside a video whose narration passes the gate cleanly —
because no banned phrase ever appears in the narration.

So `veo.prompt_problems()` is a second deterministic gate, on the prompt, at the point where text
becomes a billable request. Six rule families: product UI or screenshots, readable text or logos,
balances and P&L, performance figures, testimonials, and chart shapes implying a return. Refusal,
not filtering: a cleaned-up prompt was still written by someone who wanted the forbidden frame,
and the operator should know that rather than receive a quietly different clip.

The storyboard planner is instructed against these rules *and* every prompt it returns is
re-checked. The instruction is a request; the check is the rule.

## 3. API contracts

All server-rendered, matching the existing admin area. No JSON API is added, because nothing
outside the browser and the job queue is a caller.

| Method | Path | Role | Effect |
| --- | --- | --- | --- |
| GET | `/admin/veo` | viewer | Provider status, spend, rendering capability, history |
| GET | `/admin/veo/new` | editor | Campaign form |
| POST | `/admin/veo/new` | editor | Plan a storyboard, create a pack. **Not billable.** |
| GET | `/admin/veo/{pack_id}` | viewer | Scenes, budget, spend trail |
| POST | `/admin/veo/{pack_id}/generate` | editor | **Authorises spending.** Queues submit jobs. |
| POST | `/admin/veo/{pack_id}/cancel` | editor | Stop pack and its queued jobs |
| POST | `/admin/veo/{pack_id}/review` | editor | Hand to `publishing.create_item` |
| POST | `/admin/veo/{pack_id}/budget` | admin | Set or clear the ceiling |
| POST | `/admin/veo/scene/{id}/retry` | editor | Re-run one scene, optionally re-prompted |
| POST | `/admin/veo/scene/{id}/cancel` | editor | Stop one scene |

Planning and generating are deliberately separate requests. A cost estimate nobody read is not a
cost control, so the pack page shows the prompts and the estimate, and spending needs a second,
explicit action.

## 4. Database schema (migration 018)

`017_payout_holds.sql` was the maximum when this was written, so this is `018_veo_scenes.sql`.
Additive, idempotent (`IF NOT EXISTS` throughout), and it alters nothing an earlier file created.

```
veo_scene_packs    one storyboarded campaign
  org_id, project_id→video_projects(SET NULL), requested_by→users(NOT NULL),
  model, model_tier, aspect_ratio, resolution, scene_count, platforms[],
  status(planning|generating|ready|partial|failed|cancelled),
  estimated_cost_usd, actual_cost_usd, budget_usd, timestamps

veo_scenes         one provider operation, one stored clip
  org_id, scene_pack_id→packs(CASCADE), project_id, scene_index,
  prompt, negative_prompt, model, duration_seconds CHECK IN (4,6,8),
  aspect_ratio, resolution, reference_asset_id→media_assets(SET NULL),
  provider_operation_id,          ← the resumption token
  status(queued|submitting|processing|storing|ready|failed|blocked|cancelled),
  media_asset_id→media_assets, storage_key, width, height, duration_actual_s,
  estimated_cost_usd, actual_cost_usd, retry_count, poll_count, timestamps
  UNIQUE (scene_pack_id, scene_index)   ← duplicate-generation guard

veo_usage_events   append-only spend and outcome trail
  org_id, scene_pack_id, scene_id, actor_id,
  event(submitted|completed|failed|cancelled|blocked|retried|stored),
  model, billed_seconds, estimated_cost_usd, detail, at
```

### Three design decisions worth defending

**A scene is a row, not an element of `video_projects.artefacts`.** The existing pipeline models
one project with seven stages and a JSONB artefact bag, which fits a narrated explainer. It does
not fit a storyboard, because the unit of failure differs: scene 4 can be refused while 1, 2, 3
and 5 are paid for and stored. As JSONB that is an array whose element status every worker tick
must read, mutate and write back — with no row to lock and no constraint to stop two ticks
submitting scene 4 twice. Here a duplicate submission is a duplicate charge.

**`veo_usage_events` is separate from `veo_scenes`.** A scene row is mutable state; this is
history. A scene retried four times is one row there and five here, and "what did this campaign
cost including the attempts that produced nothing" is only answerable from the history.
`video_project_events` is not reused: its columns are model tokens, these are video-seconds.

**Cost columns are three-valued.** `estimated_cost_usd` is NULL when no rate is configured, and
NULL is not zero — zero renders as "this is free", the one thing an operator must never be told
about a billable provider. `actual_cost_usd` stays NULL until a figure arrives from outside the
application, because the Veo API returns no per-request price. Nothing writes it from an estimate.

## 5. Job and scene state machines

### Why submission and polling are separate jobs

`jobs.LEASE_MINUTES` is 15 and `reap()` returns any older claim to the queue. A generation can
take 30 minutes. A handler that submitted and then polled would lose its lease mid-flight, be
reaped, be re-claimed, and **submit the same scene again** — a second charge.

```
veo_submit  claim queued→submitting · call Veo · persist operation name
            → processing · enqueue poll #1                        (~2 s)
veo_poll    read operation
              not done → poll_count+1 · enqueue poll #n+1 · return  (~1 s)
              done     → storing · fetch MP4 · store · media_assets
                       → ready                                     (~5 s)
```

Nothing blocks. The only state crossing a tick boundary is
`veo_scenes.provider_operation_id`, which is why a worker crash, a deploy or an expired lease
costs one poll interval rather than one generation.

Storing happens **inline in the poll handler**, not as a third job. It is one clip's download and
one S3 put — seconds, well inside the lease — and a separate job would have to re-poll to recover
the bytes, which for an inline-bytes response means asking the provider for the payload twice.

### Scene states

```
                 ┌─────────── retry (operator, optionally re-prompted) ──────────┐
                 ▼                                                              │
 planning ──► queued ──► submitting ──► processing ──► storing ──► ready         │
                 │            │             │            │                      │
                 │            │             ├─ timeout ──┼──► failed ───────────►┤
                 │            ├─ dead worker ────────────┼──► failed (possible   │
                 │            │                          │     untracked charge) │
                 ├─ budget ───┴─ refusal / invalid ──────┴──► blocked ──────────►┘
                 └─ operator ──────────────────────────────► cancelled
```

`submitting` is its own state because it is the window in which money is spent but no operation
id is known. A worker dying there leaves a row that must **not** be resubmitted:
`reap_stuck_submissions` moves it to `failed` with the possible charge stated, and leaves
reconciliation to a person. The application will not guess.

`partial` on a pack is a real outcome, not a rounding of `ready`: a five-scene advertisement with
four clips cannot be composed as intended, and calling it ready hands the operator a cut with a
hole in it.

### Three guards against paying twice

1. **Derived idempotency keys.** `veo:scene:{id}:submit`, and `veo:scene:{id}:poll:{poll_count}`
   where the counter is a column. A repeated tick re-derives the key it already used and
   `jobs.enqueue` returns the existing row. A random key would queue a second poll chain per tick.
2. **A conditional claim.** `UPDATE ... SET status='submitting' WHERE status='queued' RETURNING *`
   returns no row to the loser, so two workers racing past guard 1 cannot both call the provider.
3. **A schema constraint.** `uq_veo_scenes_slot` makes scene 4 of pack 9 unique, so no planner bug
   can produce a second one to submit.

A deliberate retry clears the previous attempt's keys first — otherwise `jobs.enqueue` finds the
old `submit` key and returns the completed job instead of queueing work. Correct for a duplicate
request, wrong for a deliberate re-run. `video.retry_stage` makes the same move for the same
reason.

## 6. Storage flow

```
Veo operation completes
  ├─ inline bytes  (default: VEO_OUTPUT_GCS_URI empty — no bucket, no GCS IAM grant)
  └─ gs:// object  → veo.download_gcs()  authenticated read, no signed URL, nothing public
        │
        ▼
  write to a temporary file
  video.probe_media()        dimensions, duration, codecs — read here while the file is local,
                             because a variant planner would otherwise fetch it back to learn them
  storage.save_path()        derives the key, enforces the extension allow-list, checks the MP4
                             signature, computes SHA-256 — one pass, one abstraction
        ▼
  media_assets  (kind='video', origin='generated')   ← the same row an upload or a render creates
  veo_scenes.media_asset_id / storage_key
  video_projects.artefacts.broll.clips               ← what the renderer already reads
```

Cloud Storage, when used, is a transfer buffer. The media library has one source of truth, and
nothing in this feature calls boto3 directly.

## 7. Cost calculation

```
estimate = rate[tier] × duration_seconds × takes        rate None ⇒ estimate None
```

Enforced at two points, both before the provider is called because that is the only point at
which refusing is free: `VEO_MAX_USD_PER_REQUEST` in `veo.validate()`, and the pack budget in the
submit handler — re-checked there rather than at creation, since siblings may have been submitted
in between.

The dashboard reports five distinct things and does not let them blur:

| Measure | Source |
| --- | --- |
| Estimated, all submissions | Sum over every `submitted` event, failures included — a refused generation can still be billed |
| Estimated, usable clips | The part that produced a stored clip; the gap is spend on nothing |
| Provider-reported | "not available" — the API returns no per-request price |
| Invoice-confirmed | Only `actual_cost_usd`, written only by a person reconciling the bill |
| Unpriced submissions | Counted separately, so `$0.00` over 40 unpriced scenes cannot read as free |

## 8. Failure recovery

| Failure | Recovery |
| --- | --- |
| Worker dies during submit | `reap_stuck_submissions` → `failed`, possible charge stated, not requeued |
| Worker dies during poll | `jobs.reap()` requeues the poll; the operation name is persisted, so nothing is lost |
| Worker dies during store | Scene returns to `processing`; the next poll retries the transfer, which is free |
| Rate limit | `VeoRateLimited` → scene back to `queued`, queue's exponential backoff |
| Safety refusal | `blocked`, never retried; operator re-prompts |
| Operation timeout | `failed`, cancel attempted, charge warning; not auto-resubmitted |
| Provider returns no video | `blocked` with the filtered-output count; treated as a refusal |
| Storage failure | Retried with backoff; the generation is already paid for |
| `ffprobe` absent | Clip stored with null metadata rather than lost |
| SDK field renamed | `_config` drops the unknown keyword and keeps the request |

## 9. Security model

| Concern | Control |
| --- | --- |
| Credentials | ADC only. No credential variable, no API key, nothing to leak through this module. |
| Key files | Never committed, never in `.env.example`, mounted read-only when used. WIF preferred. |
| IAM | `roles/aiplatform.user`; `roles/storage.objectViewer` on the output bucket only if GCS is used. |
| Disclosure | Status renders variable *names* and never values, the project id or the principal. |
| Provider error bodies | Classified then discarded; only the exception type name survives. |
| Authorisation | Every route carries a role dependency; `test_prop_route_roles` asserts it application-wide. |
| Tenancy | `org_id` from the session user's row, never from a request parameter; every query is scoped. |
| Billable actions | `editor` minimum; budget changes `admin`. No unauthenticated path creates a job. |
| Storage | Keys derived by `storage.build_key`; no public URL; existing secure media routes. |
| Audit | `audit()` on create, start, retry, cancel, budget change and review hand-off. |
| Log hygiene | The worker installs the same `safe.RedactingFilter` the API does. |

## 10. Production deployment

### What is actually deployed today, verified

| | Live production | The Terraform path in `infra/aws/` |
| --- | --- | --- |
| Compute | **Lightsail** `vq-growth-2gb`, 2 vCPU / 2 GB, `ap-south-1a` | **EC2** `i-0e56f710bca007605`, t4g.medium, `ap-south-1c` |
| Address | static `16.4.71.123` | EIP `13.200.216.222` |
| DNS | `growth.vyomquant.in` → 16.4.71.123 ✓ | nothing points at it |
| Compose | `docker-compose.lean.yml`, 7 services | `docker-compose.yml`, 5 services |
| App dir | `/srv/vq/app` | `/opt/vq/app` |
| Deploy | SSH + `git pull` + `up -d --build` | `scripts/aws_deploy.sh` → SSM |
| Access | SSH key; **not** SSM-managed | SSM Run Command, Online |
| DB size | `growth-*.sql.gz` ≈ 156 KB/day | ≈ 14 KB/day — near-empty |

`growth.vyomquant.in` resolves to the Lightsail static IP, and `/health` there returns
`{"ok":true}`. **The Lightsail instance is production.** The EC2 instance is a parallel
environment that serves no domain and holds a near-empty database.

### Why `scripts/aws_deploy.sh` must not be used to ship this

Three independent reasons, and the first alone is disqualifying:

1. **It targets the wrong environment.** It deploys to the EC2 instance, not to the host serving
   the production domain.
2. **It has no Terraform backend.** `infra/aws/main.tf` declares no `backend` block and the
   checkout holds no `.tfstate`, while the real state is in
   `s3://vyomquant-terraform-state/prod/terraform.tfstate`. A local `terraform init` therefore
   starts from **empty state**, and `terraform apply -auto-approve` would create a *third* EC2
   instance, EIP, bucket, security group and budget — and `random_password` would mint fresh
   values for the generated SSM SecureStrings.
3. **`-auto-approve`.** The steering rule in `.kiro/steering/aws-infra.md` forbids applying
   without showing a plan and getting explicit approval.

The correct release path for this change is the README's documented one: SSH to the Lightsail
host, `git pull` in `/srv/vq/app`, `docker compose -f docker-compose.lean.yml up -d --build
growth-api`. It rebuilds one service, touches no volume, and runs no Terraform. Migration 018 is
applied by `migrate.run()` in the application lifespan.

### Worker deployment

No media worker is deployed anywhere today, and `video.py` has referenced
`docker-compose.worker.yml` since it was written. This feature adds that file and
`Dockerfile.worker`.

It must not go on the production host: 2 GB across seven containers, and an FFmpeg encode there
is an outage. Sizing is 2 vCPU / 4 GB minimum, 2 vCPU / 8 GB sensible, with disk budgeted at 10×
the finished video because `_render` stages every intermediate in one temporary directory.

The blocking question is database connectivity: the live stack publishes no PostgreSQL port, so a
second host cannot simply connect. Three options, in preference order — a private network/VPC, an
SSH tunnel, or resizing the existing host and running the worker there. Publishing the database
port to `0.0.0.0` is not among them. This is an infrastructure change with a cost, so it is an
operator decision, not one this design makes.

Deploy order, because reversing it is a silent outage:

1. Start the worker; confirm from its logs that ffmpeg, ffprobe and edge-tts report ok.
2. **Only then** set `JOB_EXCLUDE_KINDS=heavy` on `growth-api` and restart it.

`JOB_EXCLUDE_KINDS` is empty by default, so until step 2 the web host keeps claiming everything —
correct for the single-host deployment that exists today. Step 2 first leaves conversion,
rendering and generation queued with nothing to run them.

### Enabling generation, and verifying it for nothing first

`VEO_ENABLED` stays `false` until the worker runs, the Google Cloud project has Vertex AI enabled
with billing active, a least-privilege identity resolves on the worker, `GOOGLE_CLOUD_LOCATION`
is `us-central1`, and the per-second rates are set. The API and the dashboard start and render
correctly with every one of those missing, which is what makes enabling it a decision rather than
a scramble.

The gate in front of flipping the flag is a **preflight that submits nothing**:

```
docker compose -f docker-compose.worker.yml exec media-worker python -m app.veo
```

Four steps, none of them billable, and it exits non-zero on any failure so it can be gated on:

| Step | What a failure means |
| --- | --- |
| `config` | A variable is unset, or the region does not serve Veo |
| `sdk` | `google-genai` is not in this image — wrong host |
| `credentials` | ADC resolved **and minted an access token**. Resolution alone is not proof: it succeeds against a well-formed but revoked key |
| `model:fast` / `model:standard` | The publisher model's metadata is readable, which requires the API enabled, billing active, and `roles/aiplatform.user` |

The model read is the step that separates *configured* from *working*. Without it the first
answer to "is billing active?" arrives as a failed generation — billable, slow, and reported as
one classified sentence. If the installed SDK exposes no metadata read, the step says so and
recommends keeping `VEO_MAX_USD_PER_REQUEST` low rather than reporting a green check that proves
nothing.

It is a command and not a dashboard button because it belongs on the worker, where the
credentials are, and because `/admin/veo`'s status card deliberately makes no network call — so
the page cannot be slow for the reason it exists to report.

### Voice provider seam

The voiceover stage asks a provider for "this text, at this rate, into this file". Everything
above it — the compliance gate that approved the narration, the subtitle timing derived from the
real audio duration, the storage call, the FFmpeg mux — is written against an MP3 on disk and
cannot tell which provider produced it.

```python
video.VOICE_PROVIDERS: dict[str, VoiceProvider]     # name -> provider, registered by import
video.register_voice_provider(VoiceProvider(name=..., available=..., synthesise=...))
VIDEO_VOICE_PROVIDER=edge-tts                        # selection; unknown value blocks the stage
```

edge-tts stays the default and stays unconditional: free, keyless, and every existing project was
voiced with it. Adding a paid provider is a `register_voice_provider` call and a function in a new
module, with no edit to `video.py`.

ElevenLabs is deliberately **not** added. A provider nobody has credentials for is untestable
code, and an untested integration in the render path is worse than an absent one. The seam is the
deliverable; the second provider is a decision with a bill attached.

Two rules live in `_synthesise` rather than in each provider, so a new one cannot forget them: an
unknown provider name **blocks** rather than falling back to edge-tts (a deployment that asked for
a paid voice and silently got the free one would ship a campaign in the wrong voice with nothing
to explain it), and a zero-byte or absent output file is a failure whichever backend produced it
(the render stage downstream would otherwise mux silence over a finished visual track).
