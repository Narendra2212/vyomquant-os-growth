# Crypto News → Content Studio: audit of the actual implementation

Read from the code at `36d85a8`, not from the docs. Every claim below cites a file and line so it
can be re-checked. Where the documentation and the code disagree, the code is recorded here.

## 1. Duplicated content-generation paths

`crypto_news/content_bridge.py` has three creation paths and each produces a different kind of
record, with a different return shape, reached from the same "Create Content" button.

| Path | Trigger | Writes | Returns |
|---|---|---|---|
| `autopilot.run_once()` | `fmt in ("text","carousel")` **and** `destination_ids` non-empty (`content_bridge.py:196`) | one `autopilot_plans` row (`one_off=true`), then an `autopilot_generate` job, then `autopilot_runs` + `social_content_items` | `{"mode":"autopilot_plan","plan_id":…}` |
| `common.save_draft()` | everything else — article, or no destinations (`content_bridge.py:228`) | up to 10 `drafts` rows, one per channel | `{"mode":"drafts","drafts":[…]}` |
| `video.create_project()` | `create_video_from_story` (`content_bridge.py:294`) | one `video_projects` row + a `research` stage job | `{"video_project_id":…}` |

Consequences:

- The same user intent ("make content from this story") produces either a plan, a set of drafts,
  or a project, and the caller has to branch on `res.get("mode")` to say what happened
  (`routes.py:930`).
- There is no identifier that spans the outputs of one request. Asking "what did this click
  produce?" is unanswerable.
- `fmt="text"` with destinations and `fmt="text"` without destinations take entirely different
  code paths and land in different tables, which is invisible from the form.

A fourth path exists outside crypto news: `pipeline.start_copy_drafts()` (`pipeline.py:956`)
writes drafts from a `ThreadPoolExecutor` inside `_in_background()` (`pipeline.py:992`) — a raw
thread, not the durable queue. Work in flight is lost on restart, and nothing records the failure
beyond `log.warning` (`pipeline.py:985`).

## 2. Navigation

`nav.py:66` registers Crypto News as
`PageEntry("crypto_news", "/admin/crypto-news", "Crypto News", "viewer", "Growth", 15)` — in the
**Growth** sidebar group.

The content workflow lives in a different structure: `workspace.STAGES` (`workspace.py:52-88`)
defines the five stages (Setup / Create / Review / Publish / Results) that `ui.admin_page` renders
as the two bars at the top of every content page. Crypto News is in neither `STAGES` nor
`LEGACY_ACTIVE` (`workspace.py:93`), so a story page shows no stage bar and no tab bar. The
discovery surface and the production surface are two unconnected areas of the product.

The story *card* (`routes.py:332-374`) carries no generation action at all — only a link to the
story page. Every generation control sits on the detail page (`routes.py:617-645`), as a pair of
forms that duplicate, in miniature, what the Create stage already does.

## 3. Content creation and publishing lifecycle (as built)

Two lifecycles, depending on path.

**Via autopilot** (`autopilot.run_once` → `autopilot.py:663`):
`autopilot_plans` row → `autopilot_generate` job → `run_plan()` → `_draft_all()` →
`publishing.create_item()` → `social_content_items` (status `pending`) → `autopilot_runs` row
records the outcome → Review inbox → approve → existing publishing. Compliance runs inside
`_draft_all`.

**Via drafts** (`common.save_draft` → `common.py:33`):
`compliance.check()` runs first, then one `drafts` row with
`status = 'rejected' | 'auto_approved' | 'pending'`. Drafts surface on `/admin/pipeline/review`
grouped by `batch_id`. There is **no** `org_id` on `drafts` — see §6.

## 4. Video project lifecycle

`video.create_project()` (`video.py:310`) inserts a `video_projects` row at
`stage='research', status='queued'`, writes a `research` stage job, and the stage chain advances
through `STAGES` (`video.py:170`): research → script → compliance → storyboard → voiceover →
broll → render → seo → review → done. `approve_script=True` parks the project at
`status='awaiting_script'` until `approve_script()` (`video.py:418`).

The bridge passes the evidence package as `extra_artefacts={"crypto_news": evidence}`
(`content_bridge.py:305`), so the story snapshot does survive inside `video_projects.artefacts`.
This is the one provenance link in the subsystem that works correctly.

## 5. Missing provenance links

- **`content_item_ids` holds the wrong ids.** The column is declared
  `content_item_ids BIGINT[]` (`043_crypto_news.sql:145`), named for `social_content_items`, but
  `content_bridge.py:208` appends `plan["id"]` — an **`autopilot_plans`** id. Nothing resolves the
  array back to anything, and no reader of this column exists.
- **Drafts have no provenance row.** The story id and the whole evidence package are written into
  `drafts.compliance` with `compliance = compliance || %s::jsonb` (`content_bridge.py:243`). That
  column is the compliance result the reviewer reads; provenance is being smuggled through it.
  Draft ids are never appended to `content_item_ids` either, so a draft's origin is only
  discoverable by parsing a JSONB column that is meant for something else.
- **No reverse lookup.** Both `content_item_ids` and `video_project_ids` are denormalised arrays
  with no foreign keys and no index. "Which story produced this item?" requires an array scan of
  every story.
- **Evidence is re-derived, not snapshotted.** `build_evidence_package()` reads the story live
  every time. Once scores move or verification status changes, the evidence attached to an
  already-generated draft no longer matches what the copy was written from.

## 6. Tenant isolation defect in the draft path

`drafts` is created in `001_schema.sql:39` with no `org_id`, and no later migration adds one
(the only `ALTER TABLE drafts` statements are `002:3-4` kind constraint, `003:8-9` `batch_id` and
`scheduled_at`, `004:44` `decided_by`). `common.save_draft()` (`common.py:33`) takes no org
argument and inserts none.

So every draft the news bridge creates through Case 2 is **globally visible**, not org-scoped,
while the story it came from is org-scoped (`crypto_news_stories.org_id`). This is the single most
serious finding in the audit: Part 13's isolation requirement is not met on the path the bridge
uses by default. `content_batches` (`003_content_studio.sql:2`) has no `org_id` either.

## 7. Asynchronous job status and result handling

Job handlers exist and are registered: `crypto_news_create_content` and
`crypto_news_create_video` (`crypto_news/jobs.py:88,110`), reached through
`content_bridge.enqueue_content_job` / `enqueue_video_job` (`content_bridge.py:340,351`).

**The web UI does not use them.** `ui_create_content` (`routes.py:913`) calls
`content_bridge.create_content_from_story()` synchronously inside the request, which loops over up
to ten channels making a blocking LLM call each (`content_bridge.py:232-253`). A ten-channel
request is ten sequential model calls inside one HTTP request. The async path is dead code from
the UI's point of view.

Idempotency keys are too coarse and never expire:

```
f"crypto_news:content:{org_id}:{story_id}:{payload.get('format','text')}"   # content_bridge.py:341
f"crypto_news:video:{org_id}:{story_id}"                                     # content_bridge.py:352
```

`jobs.enqueue` returns the **existing** row on key conflict (`jobs.py:248-255`), so a second,
deliberately different request for the same story and format — different destinations, different
channels, different angle — silently returns the first job and queues nothing, forever. The key
omits destinations, channels and angle entirely.

There is no per-output state anywhere. A run's outputs cannot be pending/generating/failed
individually, so partial success is not representable and retry-the-failed-one is impossible.

## 8. Forms that submit incompatible or incomplete fields

- The story page's create-content form offers `format` ∈ `text | carousel | article`
  (`routes.py:620-624`) and destination checkboxes, but `ui_create_content` never reads an angle,
  so every news draft is generated at the hardcoded default `angle="educational"`
  (`content_bridge.py:180`). The `llm.ANGLES` selector the Create stage offers
  (`pipeline.py:779`) is absent.
- The form posts `destination_ids` for `fmt="article"` too, where they are ignored — Case 1 only
  triggers for `text`/`carousel` (`content_bridge.py:196`), so a user who picks "Article draft"
  plus destinations gets drafts and no posting, with no indication why.
- `ui_create_video` (`routes.py:938`) accepts `pillar`, `length`, `approve_script` but not
  `voice`, `theme` or `ai_style`, although `create_video_from_story` forwards all three
  (`content_bridge.py:282-285`) and `video.create_project` accepts them (`video.py:311-313`). The
  look/voice/AI-style controls the Create stage renders (`pipeline.py:787-800`) are missing, so
  news videos silently take defaults.
- The Create stage itself submits exactly one `format` per request (`pipeline.py:886`) and calls
  `autopilot.run_once` once (`pipeline.py:915`). Multiple formats from one brief is not
  expressible in the current form or handler.

## 9. Routes and pages that should be integrated

| Existing | Status |
|---|---|
| `/admin/pipeline/create` (`pipeline.py:693`) | the real Create stage; no source concept, single format |
| `/admin/crypto-news/stories/{id}` create forms (`routes.py:617`) | duplicate mini creation UI; should hand off, not generate |
| `/admin/pipeline/review` (`pipeline.py:1007`) | the inbox; shows `drafts` by `batch_id` and items, knows nothing of stories |
| `/admin/review/{item_id}` (`reviewui.py:304`) | per-item review; no source story panel |
| `/admin/video/{project_id}` | video review; reachable from a story only via the `linked_videos` chips (`routes.py:649`) |

## 10. Test gaps

`tests/test_crypto_news_integration.py` covers disputed-story blocking, reuse of
`common.save_draft` and `video.create_project`, and org isolation of stories. It does **not**
cover:

- A story opening in the Create stage with its brief prepopulated (no such route exists yet).
- More than one format from a single request.
- Any per-output state, partial success, or retry of one failed output.
- Duplicate submission producing exactly one set of outputs.
- Draft-path org isolation — which, per §6, would fail today.
- The async job path from the UI (the UI is synchronous, so the handlers are only exercised
  directly).
- `content_item_ids` containing resolvable ids.

## Root causes

1. **No production-run identity.** Nothing models "one request → many outputs", so every
   downstream requirement (progress, partial success, retry, provenance) has nowhere to attach.
2. **The bridge chose generators per-format instead of orchestrating them.** Format and
   destination presence pick a code path, which is why one button has three behaviours.
3. **Provenance was bolted onto whatever column was nearest** — a mislabelled array and the
   compliance JSONB — instead of a relation.
4. **`drafts` predates multi-tenancy** and was reused by a multi-tenant subsystem without adding
   `org_id`.
5. **The async plumbing was built but never wired to the UI**, so the blocking path became the
   real one.
