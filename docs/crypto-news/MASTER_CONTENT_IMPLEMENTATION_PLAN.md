# Master content implementation plan and checklist

The persistent checklist for the news-led content engine. A box is ticked only when the code is
written **and** a test proves it on real or stored artefacts. Production-only items are listed
separately: they cannot be ticked from a local run.

## The rule every path follows

```
NEWS HOOK -> NEWS EXPLANATION -> TRANSITION -> VYOMQUANT ADVERTISEMENT -> CTA
```

One structured creative brief per run (`crypto_news/creative_brief.py`) holds the story-specific
hook, the attributed explanation, the transition, the approved advertisement and the CTA. Every
generator reads it. The advertisement wording comes from `brand_promotion` (which reads
`data/product_facts.json`), never from the model.

## Decisions

| Decision | Why |
|---|---|
| Extend `content_orchestrator`; no new service | The run, output, job and reconcile model already exists. Adding a second one would split state. |
| The format chooses the generator, never the destinations | Defect 1 in the audit. Destinations receive a finished, validated asset afterwards. |
| Destination-less carousel outputs are first-class (`generated_asset_type='carousel'` with a manifest) | Generation must not need a connected account. The manifest is the reviewable artefact. |
| Distribution reuses autopilot's filing (`distribution_plan`, `file_carousel`, `file_video_when_done`) through a **disabled** one-off plan | It is the existing publishing path. The plan cannot fire, so it can never generate anything itself. |
| Videos get a dedicated `vyomquant_ad` scene on an internal `promo` template | The ad must be a recognisable segment, both spoken and shown. The model is never offered the template. |
| Advertisement placed by code: script stage, storyboard, SEO | A prompt is a request; the code makes it a guarantee. |
| Rendered checks open the real file: PNG decode and brand regions, QR read-back with OpenCV, a final-cut frame matched to the ad scene's own frame, ASR when available | "FFmpeg exited 0" is not evidence. No OCR engine ships in the worker, so brand marks are checked by contrast inside the regions the templates reserve, and URLs are checked exactly through the QR code. |
| Fail closed: missing verification means `brand_blocked` | An absent artefact must never pass by being absent (audit item 9). |
| End card at least 5 s | The house ASCI rule: the full disclosure on screen for at least five seconds. |

## Checklist

### Phase 2: routing (done)
- [x] Video always goes through `_generate_video` (evidence, brief, ad segment), with or without destinations.
- [x] Carousel always gets a slot and goes through `_generate_carousel`.
- [x] Text with no destination and no channel drafts the default platforms.
- [x] Carousels queue on the heavy kind `content_output_carousel` (worker only).
- [x] Scheduled autopilot news video and carousel use the same evidence, brief and promotion (`content_orchestrator.news_inputs`).
- [x] A news carousel that fails brand validation is never filed by autopilot.

### Phase 3: creative brief (done)
- [x] `creative_brief.build`: hook candidates by style, attributed news, caveat, transition, advert, CTA, compliance rules.
- [x] Schema validation before anything reaches a model. No hype words. An unverified story never gets a "breaking" framing.
- [x] Stored on the run (`editorial_brief.creative_brief`); the evidence snapshot is untouched.

### Phase 4: advertising engine (done)
- [x] `CAPABILITY_ACTIONS` and `TRANSITIONS` per CTA key, checked against `product_facts.json` at import.
- [x] The video ad names VyomQuant as an algorithmic crypto trading platform, with one capability and a CTA.
- [x] Policy version bumped to `2026-12-22.1` and recorded on every output.

### Phase 5: text (done)
- [x] `news_first`: no brand in the hook; attribution added when missing (short on X).
- [x] Promotion appended by `ensure`; validated on the stored body after compliance.

### Phase 6: carousel (done)
- [x] `enforce_carousel`: hook, news, source slide, `promo` slide, CTA. The model's brand and CTA slides are dropped.
- [x] New slide kinds `source` and `promo` in both renderers.
- [x] Every PNG verified: decode, 1080×1350, not blank, brand regions drawn, QR read back on the last slide.
- [x] Manifest on the output (asset ids, order, role, size, bytes, sha256, verification, brand check, renderer).
- [x] Slide previews, download, and approve/reject in Content Studio.

### Phase 7: video (done)
- [x] Script stage places the approved segment after the news and strips stray brand sentences.
- [x] Storyboard splits the narration into hook, news, transition, `vyomquant_ad` and disclaimer scenes.
- [x] The ad scene cannot be deleted, and cannot be edited to drop the brand or its product context.
- [x] Render stores `subtitles_text` and `verification` (ad visible, QR decodes, disclaimer ≥ 5 s, ASR when available).
- [x] `validate_video` checks the spoken narration, the scene order, subtitles, description and render verification.
- [x] A verified video is handed to destinations through `sweep_videos`.

### Phase 8: tests and reports (done locally)
- [x] `tests/test_news_led_content.py`: unit, PostgreSQL integration, real carousel render, real video render.
- [x] Existing suites updated where the spec reverses old behaviour (two tests, documented in the verification report).
- [x] Test isolation: news rows purged by every fixture that creates organisations.
- [x] `MASTER_CONTENT_END_TO_END_VERIFICATION.md`.

### Production-only (cannot be ticked from here)
- [ ] Merge, deploy, then run migration 046 (applied by the existing migrator on start).
- [ ] Rebuild the worker image so `opencv-python-headless` is installed (QR read-back).
- [ ] Allow `huggingface.co` from the worker, or pre-cache `faster-whisper` `base.en`, so the spoken-advertisement check runs. Without it the check reports "not checked" instead of passing or failing.
- [ ] One production news run of text, carousel and video, inspected end to end.
- [ ] Browser screenshots of the Content Studio run panel in production.
