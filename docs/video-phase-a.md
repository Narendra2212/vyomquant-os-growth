# Video Phase A: the storyboard engine

## What a person does

1. **Videos → New video.** Topic (or paste a script), length, and "Video style: Storyboard".
   Leave "Show me the script and scenes first" ticked.
2. **Storyboard.** About a minute later the project page shows every scene: what is said, the
   picture type (title, bullets, big number, steps, side-by-side, quote, product screen, stock,
   call to action) and the words on screen. Edit, reorder, add, delete, or restore an earlier
   version of any scene. Every save is compliance-checked. The page shows what has been spent so
   far and what the next render will cost.
3. **Make the video.** Voice and render run on the media worker. Only scenes that changed are
   re-made.
4. **Watch and approve** on the Review page (unchanged). "Ask for changes" reopens the
   storyboard instead of re-rolling the whole video.

## Pipeline

```
research → script → compliance → storyboard ─(waits for you)→ voiceover → broll → render → seo → review
                                  1 Grok call                  per scene     (no-op)  per scene + QC
```

| Stage | What runs | Where | Cost |
|---|---|---|---|
| research, script, compliance | Grok (existing) | fast lane on the web host | a few cents |
| storyboard | `storyboard.build`: sentence split + ONE Grok call returning template + on-screen text per scene | fast lane | ~1-2k tokens |
| voiceover | `storyboard.voice`: each scene voiced (edge-tts, or VoxCPM2), word timings from faster-whisper `tiny.en` | worker | free (edge-tts) |
| render | `storyboard.render`: each scene rendered by HyperFrames (HTML+GSAP → MP4), then joined, karaoke captions burned, logo/CTA/disclaimer/music by the existing `_mux`, quality check, vertical Short | worker | ~1× real time of CPU |

Projects created before this change, or created with "Classic", keep the old path; the
storyboard stage passes them straight through.

## Cost controls

- **One model call per storyboard.** Grok writes template names and short strings, never markup.
- **Content-addressed cache** (`media_cache`): voice keyed by provider + voice + text; scene
  render keyed by template version + props + length + size + brand. Editing one scene re-voices
  and re-renders that scene only. Page captures are cached for a day.
- **Static backgrounds.** Measured: animating the full-frame background doubled render time
  (12.4 s vs 6.2 s for a 4 s scene); with only the text animated a scene renders in about its
  own length.
- **One render at a time, one Chrome worker** (`-w 1`, ~300 MB). HyperFrames' `--wait` queues a
  second render behind the first.
- **No idle polling.** Workers `LISTEN growth_jobs`; an insert trigger notifies them. They wake
  at once for new work and otherwise only when a scheduled job falls due (fallback 60 s, was
  10 s polling).
- **GPU only when needed, no paid footage API.** Google Veo (billed per second) is removed from
  Setup and the menus. One self-hosted GPU server (`infra/gpu-media`) runs VoxCPM2 (voice),
  Wan2.2-TI2V-5B (AI footage) and FLUX.1-schnell (images), one model at a time. The instance is
  started when needed and stopped after 10 idle minutes. AI footage is limited to
  `VIDEO_MAX_AI_SCENES` (3) scenes per video and cached by prompt.
- **Spend is shown.** Every stage records its Grok tokens and dollars (`llm.usage_meter`) and
  worker seconds; the storyboard card totals them and estimates the next render.

## Why Postgres and not Redis

The queue is already Postgres (`FOR UPDATE SKIP LOCKED`). The back-pressure concern was idle
workers querying the table every few seconds. `LISTEN/NOTIFY` removes that without a new
service to run, secure and back up: an idle worker holds one quiet connection and runs one
query per wake-up. At this volume (a handful of videos a day) Redis would add operational cost
and no throughput.

## Memory during a render (media worker, 3.8 GB)

| Process | Peak |
|---|---|
| worker Python + faster-whisper tiny.en | ~350 MB |
| HyperFrames node + 1 headless Chrome | ~300-450 MB |
| FFmpeg join + captions + final encode (1080p) | ~400-700 MB |
| Total | ~1.2-1.5 GB, one render at a time |

## Quality check (`storyboard.quality_check`)

Blocking: video and audio streams present, resolution as planned, length within 3 % (≥1.5 s)
of the narration. Advisory, shown on the page: loudness (EBU R128), silences over 2.5 s, black
stretches over 1.5 s.

## Settings (Setup → Video and voice)

`VIDEO_ENGINE`, `VIDEO_VOICE_PROVIDER` (edge-tts | voxcpm), `VIDEO_TTS_VOICE`,
`VOXCPM_VOICE_PROMPT`; Setup → Self-hosted GPU: `GPU_MEDIA_URL`, `GPU_MEDIA_API_KEY`,
`GPU_MEDIA_INSTANCE_ID`, `VIDEO_AI_FOOTAGE`. Environment-only: `VIDEO_MAX_AI_SCENES` (3),
`GPU_MEDIA_USD_PER_HOUR` (2.2), `GPU_MEDIA_VIDEO_STEPS` (30),
`VIDEO_SCENE_SECONDS` (9), `VIDEO_CAPTION_MODEL` (tiny.en), `VIDEO_PRODUCT_SITE`,
`VIDEO_WORKER_USD_PER_HOUR` (0.0605), `GPU_MEDIA_IDLE_MINUTES` (10).
