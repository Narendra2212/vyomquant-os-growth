# Master content system audit: trending crypto news to branded content

Audited against `main` at `26dfa9c` ("Mandatory VyomQuant promotion on every news-derived
output"), on 2026-12-22. Every finding below was reproduced from the code path or by a test. A
missing document alone is not counted as a defect. Fixes are on branch
`claude/hopeful-turing-f4f6ml`; see `MASTER_CONTENT_IMPLEMENTATION_PLAN.md` and
`MASTER_CONTENT_END_TO_END_VERIFICATION.md`.

Classification key:

- **CD**: confirmed defect
- **II**: incomplete implementation
- **RC**: missing runtime configuration
- **UP**: unverified production behaviour
- **NF**: new functionality required

## 1. Current lifecycle, as the code runs it

```
crypto_news_stories (ingest -> dedupe -> cluster -> categorise -> trend/relevance -> verify)
  -> Content Studio handoff  /admin/pipeline/create?source_type=crypto_news&source_id=N
  -> content_orchestrator.create_content_run
       content_runs (brief, brand_required, policy version)
       content_run_sources (immutable evidence_snapshot)
       content_run_outputs (one slot per format/channel)  -> one job per slot
  -> content_output_generate_job
       text/article draft    -> llm -> brand_promotion.ensure -> common.save_draft (compliance)
       destination text      -> autopilot.run_once -> plan -> social_content_items
       video                 -> video.create_project -> 9 stages
  -> content_orchestrator.sweep (reconcile artefact state -> output state, brand validation)
  -> Review (drafts, social_content_items, video page) -> approval -> publishing
```

Scheduled autopilot can also pick a news story (`content_bridge.select_autopilot_topic`) and
generate text, a carousel or a video outside Content Studio.

## 2. Data contract for one selected story

This is what `content_bridge.build_evidence_package` snapshots into
`content_run_sources.evidence_snapshot`.

| Field | Present | Source |
|---|---|---|
| story ID | yes | `crypto_news_stories.id` |
| headline, summary | yes (sanitised for prompts) | `primary_title`, `summary` |
| category | yes | `category` |
| event type | on the story, **not in the snapshot** | `event_type` (read separately by the resolver) |
| affected assets | yes | `asset_symbols` |
| trend label | on the story, **not in the snapshot** | `trend_label` |
| trend and relevance scores | yes | `trend_score`, `relevance_score` |
| first/latest seen | **not in the snapshot** | `first_seen_at`, `last_seen_at` on the story |
| publication timestamps | yes, per source | `published_at` / `discovered_at` |
| independent source count | in `market_relevance` text only | `independent_source_count` |
| publisher names, canonical URLs | yes (up to 10) | story provenance |
| verification status | yes | `verification_status` |
| supporting claims | yes, as `verified_facts` / `unverified_claims` | `supporting_claims` |
| contradictory claims | yes, `disputed_claims` | `contradictory_claims` |
| editorial notes | **absent** | no column feeds the snapshot |
| source provenance | yes (`relationship`: independent/syndicated) | `publisher_relationship` |
| immutable snapshot | yes | `content_run_sources` is never updated |

Missing fields are reported, not invented. Event type and trend label reach the run through the
resolver (`editorial_brief.category/event_type/trend_label`), so the brand hook still uses them.

## 3. Component matrix

| # | Component | Existing implementation | Finding | Class | Evidence or test |
|---|---|---|---|---|---|
| 1 | Orchestrator routing (`content_output_generate_job`) | branches on channel, then **destinations**, then format | A video with destinations chosen went to `_generate_destination_post` → `autopilot.run_once` → `_start_video`, which got no evidence, no direction and no `brand_promotion` artefact. The output never got a brand check. | CD | `TestRouting::test_a_video_takes_the_same_evidence_path_with_or_without_destinations` (failed before the fix) |
| 2 | `_plan_slots` | carousel slot only `if destinations` | A carousel with no destination produced no slot; the run was refused with "Nothing to make". Text with no destination and no channel also produced nothing. | CD | `test_a_carousel_is_planned_without_any_destination`, `test_text_with_no_destination_and_no_channel_still_drafts` |
| 3 | Carousel copy (`autopilot.carousel_copy`) | `carousel_copy(topic, angle)` | Received only the topic string and angle. `plan.direction`, which holds the evidence for a run, was never passed. A news carousel was a generic VyomQuant carousel. | CD | code read: `autopilot_carousel_job` called `carousel_copy(run["topic"], run["angle"])` |
| 4 | `brand_promotion.validate_carousel` | defined | **Never called** by any production path. | CD | `grep validate_carousel` returned only its definition |
| 5 | Carousel rendering validation | `carousel.render` stores PNGs | No image was opened after rendering: no decode, size, blank, brand-mark or QR check. | II | — |
| 6 | Video advertisement placement (`video._with_brand_line`) | appends one line when the brand is absent | The line was appended at the end of the script. A model-written brand mention in the hook was kept, and no distinct ad segment existed. The spoken disclaimer was added after it at compliance. | II | `test_a_stray_mention_is_replaced_by_the_dedicated_segment_after_the_news` |
| 7 | Video ad wording (`video_brief`) | "VyomQuant lets you backtest…" | Did not describe VyomQuant as an algorithmic crypto trading platform. No transition, no separate CTA. | II | — |
| 8 | Storyboard scenes | one Grok plan, last scene "cta" | No scene was the advertisement. The editor could delete or reword it away. Nothing recorded which scene was news and which was promotion. | NF | `test_the_ad_scene_cannot_be_deleted_or_edited_away` |
| 9 | `validate_video` | checks `script.narration`, `render.subtitles_text`, SEO | Read `script.narration`, not the spoken `narration_final` that scene edits change. The storyboard render never wrote `subtitles_text` or `branding`, so for every storyboard video the subtitle and on-screen checks were silently skipped. Absence counted as a pass. | CD | `test_a_rendered_video_must_carry_its_verification` |
| 10 | `validate_video` description | `" ".join(...)` of empty fields | An empty SEO dict produced `"  "`, which is truthy, so a video with no SEO yet failed on "description". | CD | caught by `test_validation_fails_without_an_ad_scene_or_with_it_before_the_news` |
| 11 | Rendered-video verification | QC checks streams, duration, silence | Nothing confirmed that the ad was on screen in the final file, that the end-card QR decodes, or that the disclaimer is shown for at least 5 s. | NF | `TestVideoRendered` |
| 12 | ASCI disclosure duration | end card `VIDEO_END_CARD_SECONDS=4.5` | The end card carrying the full disclosure lasted 4.5 s, short of the house rule's 5 s. | CD | `storyboard.END_CARD_SECONDS` |
| 13 | Scheduled autopilot, news video | `_start_video(..., crypto_news_story_id)` | The story id was recorded on the run but never used: no evidence, no ad segment. | CD | code read |
| 14 | Scheduled autopilot, news carousel | `autopilot_carousel_job` | No evidence, no brand enforcement, no validation; it could file an unbranded news carousel. | CD | code read |
| 15 | Text drafts | `ensure` appends the promotion | Promotion and compliance were verified on the stored body (good). Nothing stopped the brand from opening the post, and nothing added publisher attribution when the model omitted it. | II | `TestText` |
| 16 | Creative brief | evidence-as-direction text only | No structured hook, transition, ad and CTA. Each generator improvised its own order. | NF | `TestCreativeBrief` |
| 17 | Content Studio UI | run panel, retry, brand cell | Carousel slides were not previewable. A destination-less output could not be approved or rejected. The notice did not mention the video ad segment. | II | `pipeline._output_link`, `pipeline_review_output` |
| 18 | Worker routing | `HEAVY_KINDS` includes `autopilot_carousel` | A Content Studio carousel would have run under `content_output_generate`, a non-heavy kind, on the web host, which has no headless Chrome. | CD | `test_carousel_outputs_queue_on_the_heavy_worker_kind` |
| 19 | QR read-back | `segno` draws the code | No decoder was installed in the worker image to read it back. | RC | `requirements-worker.txt` (now adds `opencv-python-headless`) |
| 20 | Spoken-brand check | `faster-whisper` is in the worker image | Not used for verification. The worker needs network access to Hugging Face to download the model on first use. | UP | `media_verify.transcribe`; see the verification report |
| 21 | Test isolation | suites delete `organisations` | `test_content_studio` and the crypto-news suites leave `crypto_news_sources` rows behind, so a later suite that deletes organisations fails on a foreign key. This was **already broken** on `main`. | CD (tests) | reproduced: `test_carousel_design` errors after the crypto-news suites |
| 22 | News ingestion, dedupe, clustering, scoring, verification | `crypto_news/*` | Covered by the existing unit and integration suites. No defect found in this pass; feed health in production is not verified from here. | UP | `tests/test_crypto_news_*` |
| 23 | n8n workflow 17 | `n8n/workflows/17_crypto_news.json` | Calls the ingest endpoint on a schedule. Not exercised here. | UP | — |

## 4. Worker and infrastructure

| Requirement | State |
|---|---|
| Five-service `docker-compose.yml` topology | unchanged |
| Media worker claims `HEAVY_KINDS` | yes; `content_output_carousel` added |
| FFmpeg and ffprobe, Pillow, fonts, HyperFrames with Chromium | in the worker image (existing) |
| QR decoding | `opencv-python-headless` added to `requirements-worker.txt` and to the CI test install |
| ASR (`faster-whisper`) | installed; it downloads its model on first use (needs `huggingface.co` from the worker) |
| Shared storage | S3 (`MEDIA_BACKEND=s3`); the API host streams assets with `/admin/media/{id}/download` |
| Secrets | never logged or echoed by this work |

## 5. What was not changed

- Protected files: `compliance.py`, `publishing.py`, `auth.py`, `orgs.py`, `db.py`,
  `migrate.py` and `growth_api/requirements.txt`.
- Shipped migrations. The one change is additive migration `046`.
- Publishing stays behind human review. Nothing in this work auto-publishes.
