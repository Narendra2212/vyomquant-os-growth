# Content Studio: production runs

One request to make content is one **production run**. A run has a brief, the sources the brief was
built from, and one output per thing it was asked to make. Each output carries its own state, its
own job and its own retry, so a five-output request that loses one output keeps the other four.

Content Studio is the Create stage of the existing pipeline (`/admin/pipeline/create`). It is not a
new page and not a new generator: every output is produced by the generator that already owned it.

## The journey

```
Crypto News (discovery)  ->  Open in Content Studio  ->  brief + formats  ->  Generate content
                                                                                    |
            Review inbox  <-  compliance  <-  the existing generators  <------------'
                  |
            Approve -> the existing publishing path
```

Crypto News stays a research surface. It no longer generates anything itself; its story cards and
story pages hand off to the Create stage with the story's evidence prefilled.

## Where each output is produced

| Output | Generator | Lands in |
|---|---|---|
| `text` / `carousel` / `video` with destinations chosen | `autopilot.run_once` (one one-off plan, every destination) | `social_content_items` via `autopilot_runs` |
| `text` for a platform with no connected destination | `llm.draft_content` + `common.save_draft` | `drafts` |
| `article` | `llm.complete_json` + `common.save_draft` | `drafts` |
| `video` with no destinations | `video.create_project` | `video_projects`, at stage `research` |

No stage of the video pipeline changed: it still runs research → script → compliance →
storyboard → voiceover → broll → render → seo → review → done, and `approve_script` still parks it
at `awaiting_script`.

## What runs in the request, and what is queued

Starting an `autopilot.run_once` or a `video.create_project` is a row insert plus an enqueue, so
those happen in the request and the page can report straight away that the pipeline is moving.
Outputs that write copy call the model, so they are queued as `content_output_generate` jobs — one
job per output. That is the fix for the old news path, which made up to ten sequential model calls
inside a single HTTP request.

## Output states

`pending → generating → generated | needs_review | compliance_blocked | approved | published |
failed`

An output is only moved past `generating` by reading the artefact it created — the
`content_orchestrator.sweep` producer in `jobs._SWEEPS` does this on every tick. A queued job is
never reported as a finished output.

`compliance_blocked` is not a failure: the draft exists and an editor can rewrite it. Only
`failed` and `compliance_blocked` outputs can be retried, and an output that already produced an
artefact refuses a retry so a second copy cannot be made.

## Operating it

- **Progress:** the Production runs panel on `/admin/pipeline/create`.
- **Retry one output:** the retry button on that panel (`POST /admin/pipeline/output/{id}/retry`,
  admin only).
- **Reconcile by hand:** `content_orchestrator.sweep()` is idempotent and safe to call at any time.
- **Provenance of an item under review:** the "What this was made from" card on
  `/admin/review/{item_id}` shows the run, the brief, the story and the reporting it cited.
- **No new infrastructure.** The PostgreSQL job queue, the n8n `/jobs/run` tick and the existing
  media worker routing are unchanged. Nothing new to deploy beyond migration 044, which the app
  applies on boot.

## Migration 044

Adds `content_runs`, `content_run_outputs`, `content_run_sources`, and:

- `drafts.org_id` and `content_batches.org_id` (both `DEFAULT 1`). `drafts` predates
  multi-tenancy and had no `org_id`, so news drafts derived from one organisation's story were
  landing in a globally visible table.
- `content_run_id` on `drafts`, `video_projects` and `social_content_items`.
- `autopilot_plans.direction`, so a brief can reach `_draft_all` instead of being truncated into
  the 300-character `topic`.
- `crypto_news_stories.content_run_ids`, replacing the unread `content_item_ids` array that was
  being filled with `autopilot_plans` ids.

All additive and idempotent; existing rows keep their current meaning.
