-- v20: one place to read creative spend from, so the Veo bill stops being invisible.
--
-- Additive and idempotent like every file here: migrate.py executes all of them inside one
-- advisory lock on every application startup. This file creates no tables and changes no
-- column. It adds a view, and `CREATE OR REPLACE VIEW` is a no-op the second time.
--
-- THE PROBLEM THIS SOLVES.
--
-- Veo spend is recorded in `veo_usage_events` (018) and everything else in
-- `creative_provider_usage` (019). That split was deliberate and is still right: a Veo event is
-- a scene attempt measured in video-seconds with its own event vocabulary, and squeezing it into
-- a generic usage row would have lost the pack and scene it belongs to.
--
-- But `/admin/creative/usage` only ever read the generic table, so the single most expensive
-- provider in the system contributed exactly nothing to the dashboard that exists to answer
-- "what is this costing". An operator reading it saw Vizard, FFmpeg, storage and Adobe Express
-- totals and would reasonably conclude that was the whole bill. A cost dashboard that silently
-- omits the biggest line item is worse than no cost dashboard, because it is trusted.
--
-- WHY A VIEW RATHER THAN A UNION IN THE APPLICATION.
--
-- The dashboard runs four aggregates over this data: by provider, by unit, by campaign and by
-- month. Writing the UNION inline would mean four copies of the same projection, and the
-- failure mode of four copies is that someone fixes three. A view states the mapping once, so
-- the only way for the dashboard to disagree with itself is for the view to be wrong.
--
-- WHY A VIEW RATHER THAN COPYING VEO ROWS INTO THE GENERIC TABLE.
--
-- Copying would mean two durable records of one charge, kept in step by application code. The
-- first bug in that code double-counts money. A view has no second copy to drift: it is the
-- read-time projection of the one table that owns Veo history.
--
-- WHY THERE IS NO DOUBLE COUNTING TODAY, AND HOW THAT STAYS TRUE.
--
-- `creative_provider_usage.provider` permits 'veo', but nothing writes it: the only writer of
-- veo spend is `veostudio`, into `veo_usage_events`. The view therefore takes veo rows from the
-- Veo table and *excludes* them from the generic side, so even if something starts writing
-- veo rows to `creative_provider_usage` later, the total cannot silently double. It would show
-- up as missing rows instead, which is the direction of error that gets noticed.

-- ---------------------------------------------------------------------------------------------
-- creative_usage_all -- every billable creative operation, one row shape
-- ---------------------------------------------------------------------------------------------
-- Column meanings follow `creative_provider_usage` exactly, because that is the shape the
-- dashboard already knows how to aggregate. The Veo side fills them as follows:
--
--   provider        the literal 'veo'
--   operation_type  the event name ('submitted', 'completed', 'failed', ...), which is the
--                   closest thing Veo has to an operation and is what makes a failed attempt
--                   that still cost money visible as such
--   units_consumed  billed_seconds, with unit 'second'. Veo bills per second of generated
--                   video, so this is a measurement rather than an estimate.
--   estimated_cost  estimated_cost_usd, NULL when no rate was configured. Never coalesced to
--                   zero: `_money()` renders NULL as the word "unknown", and a zero here would
--                   tell an operator a paid generation was free.
--   confirmed_cost  always NULL. Veo issues no per-request confirmed price back to this
--                   application, and inventing one would make reconciliation look done.
--   campaign_id     the pack's project_id, which is nullable because an operator may generate
--                   footage before deciding which campaign it serves.
--   session_id      always NULL: creative_sessions tracks OBS/Vizard/Adobe sessions, and a Veo
--                   generation is not one of them.
CREATE OR REPLACE VIEW creative_usage_all AS
SELECT u.id,
       'creative_provider_usage'::text AS source_table,
       u.org_id,
       u.campaign_id,
       u.session_id,
       u.actor_id,
       u.provider,
       u.model_or_service,
       u.operation_type,
       u.request_reference,
       u.units_consumed,
       u.unit,
       u.estimated_cost,
       u.confirmed_cost,
       u.currency,
       u.created_at
  FROM creative_provider_usage u
 WHERE u.provider <> 'veo'
UNION ALL
SELECT e.id,
       'veo_usage_events'::text AS source_table,
       e.org_id,
       p.project_id AS campaign_id,
       NULL::bigint AS session_id,
       e.actor_id,
       'veo'::text AS provider,
       e.model AS model_or_service,
       e.event AS operation_type,
       -- Enough to find the originating rows again from a dashboard line, in the same spirit as
       -- `request_reference` on the generic side.
       ('veo:pack:' || coalesce(e.scene_pack_id::text, '-')
                    || ':scene:' || coalesce(e.scene_id::text, '-')) AS request_reference,
       e.billed_seconds::numeric(14, 4) AS units_consumed,
       CASE WHEN e.billed_seconds IS NULL THEN '' ELSE 'second' END AS unit,
       e.estimated_cost_usd AS estimated_cost,
       NULL::numeric(12, 4) AS confirmed_cost,
       'USD'::text AS currency,
       e.at AS created_at
  FROM veo_usage_events e
  LEFT JOIN veo_scene_packs p ON p.id = e.scene_pack_id;

-- ---------------------------------------------------------------------------------------------
-- The usage ledger learns about distribution, not just production
-- ---------------------------------------------------------------------------------------------
-- `creative_provider_usage.provider` listed only the providers that *make* content. X bills per
-- post, so distribution can cost money too, and a cost dashboard that stops at the render is
-- only telling half the story.
--
-- Dropped and re-added rather than guarded, because PostgreSQL has no
-- `ADD CONSTRAINT IF NOT EXISTS`. 019 establishes this idiom for `media_assets.provider` and
-- this follows it exactly: the drop is `IF EXISTS`, so the pair is idempotent.
--
-- All three social platforms are admitted, not only the one that charges. Telegram and Reddit
-- are free to post to and write no ledger row today; admitting them costs nothing and means a
-- future paid tier -- or simply wanting the operation count on the dashboard -- is a code change
-- rather than a migration. `connectors.py` is explicit that only X records usage, and why.
ALTER TABLE creative_provider_usage DROP CONSTRAINT IF EXISTS creative_provider_usage_provider_check;
ALTER TABLE creative_provider_usage ADD CONSTRAINT creative_provider_usage_provider_check
  CHECK (provider IN ('veo', 'vizard', 'adobe_express', 'obs', 'tts', 'storage', 'transfer',
                      'ffmpeg', 'x', 'reddit', 'telegram'));

COMMENT ON VIEW creative_usage_all IS
  'Every billable creative operation in one row shape: creative_provider_usage plus '
  'veo_usage_events projected onto the same columns. Read by /admin/creative/usage. Veo rows '
  'are taken only from veo_usage_events, and veo rows in creative_provider_usage are excluded, '
  'so the total cannot double-count if a second writer ever appears.';
