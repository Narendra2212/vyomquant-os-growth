# Veo AI Video Studio: tasks

Each task names the files it touches and the check that proves it. A task is done when its check
passes and the full suite still passes — not when the code imports.

Status: `[x]` done in this change, `[ ]` not done, `[!]` blocked on something outside the
repository.

## 1. Audit and groundwork

- [x] **1.1** Verify the live deployment rather than trusting the README: Lightsail vs EC2, which
  host serves `growth.vyomquant.in`, Terraform backend state, backup currency.
  *Check:* DNS resolves to the Lightsail static IP; `/health` returns `{"ok":true}`; the backup
  bucket holds a `growth-*.sql.gz` from the previous night.
- [x] **1.2** Fast-forward the checkout to `origin/main`. The local copy was 20 commits behind and
  the maximum migration had moved from 016 to 017.
  *Check:* `git status` clean, `git log` matches `origin/main`, no local commits lost.
- [x] **1.3** Transcribe the Veo 3.1 contract from the provider's own documentation.
  *Check:* durations, aspect ratios, resolutions, output cap, supported region and FPS all appear
  as commented constants in `veo.py`.
- [x] **1.4** Capture a baseline full-suite run before any edit, so a later failure can be
  attributed.
  *Check:* a stored baseline result to diff against.

## 2. Database

- [x] **2.1** `growth_api/app/sql/018_veo_scenes.sql`: `veo_scene_packs`, `veo_scenes`,
  `veo_usage_events`, with org scoping, FKs, CHECKs and indexes.
  *Check:* `test_prop_migrations_idempotent` and `test_repo_state` pass; applying twice is a no-op.
- [x] **2.2** `UNIQUE (scene_pack_id, scene_index)` as the duplicate-generation guard.
  *Check:* a second insert at the same slot raises.
- [x] **2.3** Nullable cost columns, with NULL meaning unknown rather than zero.
  *Check:* a pack created with no configured rate stores NULL, and the dashboard renders
  "unknown".
- [x] **2.4** Alter no previously applied migration.
  *Check:* `test_the_baseline_files_are_unedited` passes; 001–017 are byte-identical.

## 3. Provider adapter

- [x] **3.1** `growth_api/app/veo.py` with no database, FastAPI or template import.
  *Check:* the module imports with no `GROWTH_DB_URL` set.
- [x] **3.2** Configuration readers for every documented variable, with safe defaults.
- [x] **3.3** Capability probes: enabled, SDK, credentials, project, region, models, pricing.
  *Check:* each returns `(bool, str)` naming variables and never values.
- [x] **3.4** `validate()` enforcing prompt length, tier, aspect ratio, resolution, duration,
  sample count, reference-image size/MIME/duration, and the per-request cost cap.
- [x] **3.5** The error taxonomy, with `retryable` on the type.
- [x] **3.6** `_classify` reads provider error text to choose a type and discards it.
  *Check:* no provider message substring appears in any raised message.
- [x] **3.7** `prompt_problems()`: six deterministic rule families for frames Veo must never be
  asked to invent.
- [x] **3.8** `submit`, `poll`, `cancel`, `fetch_video`, `download_gcs` — submit returning without
  waiting, poll taking only a persisted name.
- [x] **3.9** `estimate_cost_usd` returning None, never zero, when no rate is configured.
- [x] **3.10** `_CLIENT_FACTORY` injection point so tests never reach the real provider.
- [x] **3.11** Cache the credential probe: `google.auth.default()` ends in a doomed metadata
  lookup on AWS, and the dashboard renders it on every load.

## 4. Orchestration

- [x] **4.1** `growth_api/app/veostudio.py`: org-scoped reads, taking `org_id` from the session
  user and never from a parameter.
- [x] **4.2** `plan_storyboard()` through the existing `llm.py` and brand brief. No second LLM
  configuration.
- [x] **4.3** `create_pack()` — non-billable; a prompt breaking 3.7 is stored `blocked` with the
  reason rather than refused, so the operator can see and edit the offending beat.
- [x] **4.4** `start_pack()` as the separate, explicit authorisation to spend.
- [x] **4.5** `veo_submit` handler with the conditional claim.
- [x] **4.6** `veo_poll` handler: re-schedule or finish, storing inline on completion.
- [x] **4.7** Derived idempotency keys, with `poll_count` in the poll key.
- [x] **4.8** `reap_stuck_submissions`: `failed` with the possible charge stated, never requeued.
- [x] **4.9** Budget enforcement at submission, re-read because siblings may have been submitted.
- [x] **4.10** `retry_scene`, `cancel_scene`, `cancel_pack`, clearing stale idempotency keys.
- [x] **4.11** `_roll_up` with `partial` as a real outcome.
- [x] **4.12** `veo_usage_events` written on submit, store, retry, cancel, block and fail.

## 5. Storage and media library

- [x] **5.1** `_store_scene` routing every byte through `storage.save_path`. No boto3 call added.
- [x] **5.2** Register a `media_assets` row with `origin='generated'`, probed while local.
- [x] **5.3** Tolerate a missing `ffprobe` by storing null metadata rather than losing the clip.
- [x] **5.4** Authenticated GCS retrieval when `VEO_OUTPUT_GCS_URI` is set; no public URL, no
  signed URL, transfer into the existing S3 storage.

## 6. Render integration

- [x] **6.1** `video._broll` consults Veo clips; `_veo_clips` uses a deferred import to avoid the
  cycle.
- [x] **6.2** `_visual_source`: `veo` / `pexels` / `mixed`, from the project then the environment.
- [x] **6.3** Mixed leads with generated scenes and fills with stock footage.
- [x] **6.4** `veo` with no generated scene raises `StageBlocked` with what to do about it.
- [x] **6.5** No second FFmpeg implementation: a Veo clip and a Pexels clip are the same dict, so
  `_visual_track` is unchanged.
  *Check:* `tests/test_video_pipeline.py` passes unchanged.

## 7. Dashboard

- [x] **7.1** `/admin/veo` with provider status, spend, rendering capability and history.
- [x] **7.2** `/admin/veo/new` form with every required input.
- [x] **7.3** `/admin/veo/{pack_id}` with per-scene status, cost, error, retry and cancel.
- [x] **7.4** Cost estimate shown before generation is queued.
- [x] **7.5** Rendering capability stated plainly when unavailable.
- [x] **7.6** `nav.py` entry in the Content group at `order_hint` 12.
  *Check:* `test_prop_nav_regression` and `test_sidebar_layout` pass.
- [x] **7.7** Every route carries a role dependency; billable `editor`, budget `admin`.
  *Check:* `test_prop_route_roles` passes, including owner-never-refused and signed-out-redirects.
- [x] **7.8** Every page renders with Veo disabled, no credentials and no rows.

## 8. Compliance and approval

- [x] **8.1** `send_to_approval` delegating to `publishing.create_item`, which runs the existing
  gate and opens the existing queue.
- [x] **8.2** No automatic publishing path anywhere in the feature.
  *Check:* no call to `publishing.publish_target` or `approve` from `veostudio.py`.
- [x] **8.3** `audit()` on create, start, retry, cancel, budget change and review hand-off.
- [x] **8.4** `compliance.py` unmodified.

## 9. Worker deployment

- [x] **9.1** `jobs.HEAVY_KINDS`, `_exclusions()`, and optional `kinds`/`exclude_kinds` on
  `claim`/`tick`, both defaulting to None so existing callers are unaffected.
- [x] **9.2** `growth_api/app/worker.py`: tick loop, signal handling, capability report at
  startup, the same `RedactingFilter` the API installs.
- [x] **9.3** `growth_api/Dockerfile.worker` with ffmpeg and the worker requirements.
- [x] **9.4** `docker-compose.worker.yml` as a separate file, with sizing, the database
  connectivity options, and the deploy order.
  *Check:* `test_compose_declares_exactly_five_services` still passes on `docker-compose.yml`.
- [x] **9.5** `google-genai` and `google-cloud-storage` in `requirements-worker.txt` only.
  *Check:* `growth_api/requirements.txt` is unchanged.

## 10. Configuration

- [x] **10.1** Every variable documented in `.env.example` **above** the generated marker.
  *Check:* `python scripts/sync_env_example.py --check` reports in sync.
- [x] **10.2** No credential variable and no API key, since Vertex AI uses ADC.
- [x] **10.3** Rates ship empty so estimates read "unknown" rather than a stale number.
- [x] **10.4** `VEO_ENABLED=false` by default.

## 11. Tests

- [x] **11.1** `tests/test_veo.py` — adapter, no database: configuration, disabled provider,
  missing SDK, missing credentials, invalid model, invalid duration, invalid aspect ratio,
  invalid resolution, invalid prompt, reference-image rules, sample-count limits, cost estimation,
  per-request cap, error classification, non-disclosure of provider text, prompt rule families,
  operation parsing.
- [x] **11.2** `tests/test_veo_studio.py` — orchestration, with a database and a fake provider:
  pack creation, blocked prompts, scene-count limit, org isolation, role enforcement, job
  idempotency, async submission, polling, success, failure, timeout, rate limit, cancellation,
  retry, duplicate-scene prevention, storage through the abstraction, media-asset registration,
  budget enforcement, roll-up, stranded-submission reaping, render hand-off, approval hand-off,
  and no-auto-publish.
- [x] **11.3** Mocked provider operations only; the suite cannot reach the real provider.
- [!] **11.4** A separate, explicitly enabled, spend-capped real smoke test.
  *Blocked:* needs a Google Cloud project with Vertex AI enabled and billing active. The harness
  and its guard are written; it is skipped unless `VEO_SMOKE_TEST=1`, and it never runs in CI or
  during deployment.
- [x] **11.5** Existing tests unmodified.
  *Check:* `git diff --stat tests/` shows only added files.
- [x] **11.6** `tests/test_voice_provider.py` for the speech seam: selection, refusal of an
  unknown provider, per-call rate override, and the post-conditions a provider cannot skip.

## 14. Provider verification without generating (closes the gap 11.4 leaves)

- [x] **14.1** `veo.preflight()`: config, SDK, credentials-and-token, and a free publisher-model
  metadata read. Submits nothing.
- [x] **14.2** `python -m app.veo` on the worker prints each step and exits non-zero on failure,
  so flipping `VEO_ENABLED` can be gated on it.
- [x] **14.3** Dependent steps report `skipped`, not `failed`, so the output names one cause
  rather than four symptoms.
- [x] **14.4** The credential step refreshes a token rather than only resolving, because
  resolution succeeds against a well-formed but revoked key.
- [x] **14.5** An SDK with no metadata read says so instead of reporting a green check that
  proves nothing.
- [x] **14.6** Provider error text is classified and discarded here too, asserted by a test that
  binds a project identifier into the error.

## 15. Voice provider seam (Part 9)

- [x] **15.1** `VoiceProvider`, `VOICE_PROVIDERS`, `register_voice_provider`, `voice_provider()`.
- [x] **15.2** edge-tts registered as the default and left functionally untouched.
- [x] **15.3** `VIDEO_VOICE_PROVIDER` documented; an unknown value blocks with the variable named.
- [x] **15.4** Output post-conditions enforced centrally, not per provider.
- [x] **15.5** `capabilities()` keyed on the role (`voice`) rather than the vendor.
      *Check:* `caps["ffmpeg"]` and `caps["storage"]`, the two keys read elsewhere, still exist.
- [ ] **15.6** ElevenLabs itself. Not implemented on purpose: untestable without credentials, and
  an untested integration in the render path is worse than an absent one.
- [x] **15.7** Music mixing, logo placement, brand colours, CTA and the ASCI disclaimer. Done in
  §17 below after it turned out to be the largest remaining gap rather than an optional extra: a
  generated clip with no disclaimer is not publishable, so the renderer had to grow this before
  the feature was finishable at all.

## 17. Overlay and branding layer (Part 8)

- [x] **17.1** `Brand` dataclass and `brand()`: logo, music bed, colours, CTA text and font, all
  from `VIDEO_BRAND_*` configuration, with assets referenced by `media_assets.id` rather than
  file paths so the existing library stays the one source and stays org-scoped.
- [x] **17.2** `find_font()` / `font_available()` and a `overlay font` key in `capabilities()`.
- [x] **17.3** `xfade` transitions between clips, skipped when `per_clip <= overlap * 2.5`
  because a transition longer than the shot it joins is a dissolve, not a cut.
- [x] **17.4** Logo overlay with configurable corner, `amix` music bed under the voiceover with
  a configurable duck level, CTA `drawtext`, and configurable subtitle styling.
- [x] **17.5** ASCI disclaimer burned in, imported from `compliance.ASCI_FULL` / `ASCI_SHORT` and
  never retyped. Short form on vertical, because the full text wraps to four lines at 9:16.
- [x] **17.6** A missing font **blocks** the render when `VIDEO_DISCLAIMER_IN_VIDEO=true`.
  Every other overlay degrades silently and logs; this one cannot, because a video that silently
  ships without its required disclaimer is the failure mode the whole gate exists to prevent.
- [x] **17.7** `drawtext=textfile=` rather than `text=`, which removes the escaping problem for
  colons, commas, apostrophes, percent signs and backslashes instead of solving it.
- [x] **17.8** `tests/test_video_composition.py`: 40 tests against real FFmpeg, not a mocked
  subprocess. Filter graphs that parse in a unit test and fail in FFmpeg are the defect class
  this file exists to catch.

## 18. Operator control over the storyboard (Parts 2 and 6)

- [x] **18.1** Scene direction, a campaign-wide negative prompt, and a reference image on the
  campaign form, threaded through `plan_storyboard` and `create_pack`.
- [x] **18.2** Operator direction is placed *after* the absolute rules in the prompt and every
  returned prompt is re-checked, so direction shapes shots and cannot unlock a screen, a figure
  or a performance claim. Asserted by a test that tries.
- [x] **18.3** The reference image lands on the first *generatable* scene only, and is refused at
  pack creation when the campaign is not at 8 seconds — where refusing is free and the operator
  is present, rather than inside a job that retries and backs off.
- [x] **18.4** `/admin/veo` generated media library: every stored clip with its campaign, beat,
  length, format, model, estimated cost, date, storage backend and review state. The review
  column reads from `social_content_items`, so this stays a view over the existing approval
  workflow rather than a second one.
- [x] **18.5** Scene reordering (`/move`) and substitution from the media library (`/replace`).
  Reordering is a three-statement parked swap, because `uq_veo_scenes_slot` is enforced row by
  row and `CHECK (scene_index > 0)` rules out a negative sentinel.
- [x] **18.6** Substitution is how the `product_demo` beat is ever filled, and it leaves
  `estimated_cost_usd` alone: a scene that failed after a real submission cost real money, and
  zeroing the column would quietly erase that from the pack's history.
- [x] **18.7** Provider status card: last successful generation, the live queue by state, and the
  last five failures with their reasons. Configuration reading green is not the same finding as
  anything working.
- [x] **18.8** A `quota` step in `preflight()` that reads the real figure when
  `google-cloud-quotas` and `roles/cloudquotas.viewer` are both present, and otherwise reports
  the documented default *as documentation* and marks itself unverified. It never fails
  preflight: gating `VEO_ENABLED` on an optional client library would teach everyone to ignore
  the exit code.

## 16. IAM

- [x] **16.1** `infra/aws/least-privilege-proposal.md` and `.policy.json`: what `vq-deployer`
  actually needs, what to exclude and why, the media worker's S3 policy, and the Google Cloud
  roles.
- [!] **16.2** Applying it. *Blocked:* the account is shared with unrelated projects
  (`aerora-*`, `sagemaker-*`, two ISAAC-SIM instances), so narrowing a possibly-shared identity
  needs someone who knows what else uses it. The safe sequence is in §5 of that document.

## 12. Release

- [x] **12.1** Establish that `scripts/aws_deploy.sh` must not be used for this release, with the
  three reasons recorded in `design.md`.
- [!] **12.2** Deploy to the Lightsail production host.
  *Blocked:* requires pushing to `origin/main` and an SSH session to `16.4.71.123`, both of which
  are the operator's decision. The exact commands are in the completion report.
- [!] **12.3** Deploy the media worker.
  *Blocked:* needs a second host and a database connectivity decision with a cost. See
  `design.md` §10.
- [!] **12.4** Enable `VEO_ENABLED=true`.
  *Blocked:* needs 12.3, a Google Cloud project with billing, a least-privilege identity, and the
  per-second rates.
