-- v19: Creative Production Studio -- OBS devices and recordings, Vizard projects and clips,
-- Adobe Express sessions and brand kits, provider usage and budgets.
--
-- Additive and idempotent, as every file here must be: migrate.py executes all of them inside
-- one advisory lock on every application startup, so each statement is a no-op the second time.
-- Nothing in this file changes the meaning of a table an earlier migration created. The one
-- modification is `media_assets.provider`, which is a new nullable column plus a CHECK, and the
-- CHECK is dropped and re-added rather than guarded because PostgreSQL has no
-- `ADD CONSTRAINT IF NOT EXISTS`.
--
-- WHAT THIS ADDS, AND WHAT IT DELIBERATELY DOES NOT.
--
-- It does not add a media library: a recording, a clip and an imported design are all
-- `media_assets` rows written through `storage.save_path`, exactly like a Pexels download or a
-- Veo scene. It does not add an approval queue: publication is still `social_content_items` and
-- the existing approval path. It does not add a job table: `jobs` from 012 runs every new kind.
-- It does not add a renderer: `video.py`'s FFmpeg stage composes a Vizard clip with the same
-- filter chain it uses for stock footage, because by the time the clip is here it is just a
-- stored MP4 with a key.
--
-- What it does add is the state that cannot live in a JSONB bag, for the reason 018 gives about
-- Veo scenes and which applies with more force here: the unit of failure and the unit of
-- billing are the same row. One Vizard submission consumes account minutes whether or not the
-- clips are retrieved; one OBS upload is gigabytes that must resume rather than restart. Both
-- need a row a worker can claim with a conditional UPDATE and a constraint that stops a second
-- attempt, and neither is expressible in an array inside another table's column.
--
-- COST COLUMNS ARE THREE-VALUED, AS IN 018, AND FOR THE SAME REASON.
--
-- `estimated_cost` is NULL when no rate is configured, and NULL is not zero. Zero renders as
-- "this was free", which is the one thing an operator must never be told about a provider that
-- requires a paid subscription -- and Vizard's API requires exactly that. `confirmed_cost` stays
-- NULL until a figure arrives from outside this application; the Vizard API returns no
-- per-project price, so a value there means a person reconciled an invoice. Nothing in the
-- application writes it from an estimate. `units_consumed` plus `unit` is what is actually
-- measurable, and it is always written.
--
-- NO CREDENTIAL IS STORED IN PLAINTEXT ANYWHERE IN THIS FILE.
--
-- `obs_enrolment_codes.code_hash` and `obs_devices.token_hash` hold SHA-256 digests, the same
-- shape `sessions.token_hash` has used since 004. The OBS WebSocket password is not here at all
-- and has no column: it never leaves the operator's workstation, where Windows Credential
-- Manager holds it. Adobe credentials are environment configuration read server-side and are
-- likewise absent.

-- ---------------------------------------------------------------------------------------------
-- media_assets.provider -- the finer provenance question the creative library asks
-- ---------------------------------------------------------------------------------------------
-- `origin` already distinguishes 'upload' from 'generated' from 'studio', and it keeps that
-- meaning untouched. What it cannot answer is which of six generators produced a 'generated'
-- row, and that is precisely what the library filters in requirement 8.1 need: a Vizard clip, a
-- Veo scene, an FFmpeg render and a text-to-speech voiceover are all `origin='generated'` and an
-- operator looking for "the clips Vizard made for this campaign" cannot find them.
--
-- Nullable, with no backfill. An existing row's provider is genuinely unknown -- a 'generated'
-- row written before this column could have come from the render stage or the voiceover stage
-- and the row does not say -- and inferring one would put a guess in a provenance column. NULL
-- renders as "unspecified", which is true.
ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS provider TEXT;

-- Drop-then-add, because there is no ADD CONSTRAINT IF NOT EXISTS and this file runs on every
-- boot. The vocabulary is closed so a typo in application code is a database error rather than
-- an unfilterable row.
--
-- THIS LIST IS THE ONE DEFINITION, AND A LATER MIGRATION CANNOT WIDEN IT.
--
-- `migrate.run()` replays every file in order on every startup, so these two statements run
-- again after the ones that follow them. A later file that dropped this constraint and re-added
-- a wider list would be undone on the next boot -- and worse, *this* statement would then fail,
-- because `ADD CONSTRAINT` validates existing rows and a row written under the wider vocabulary
-- violates the narrower one. The symptom is every migration after this point silently not
-- running, on a deployment that was working yesterday.
--
-- So a new provenance value is added here, to this list, even though the feature that needs it
-- arrives in a later file. `024_local_clipping.sql` is where 'localclip' is explained; this is
-- where it has to be declared. Found the hard way: 024 originally widened the constraint itself
-- and the suite failed with "check constraint is violated by some row" on the second run.
ALTER TABLE media_assets DROP CONSTRAINT IF EXISTS media_assets_provider_check;
ALTER TABLE media_assets ADD CONSTRAINT media_assets_provider_check
  CHECK (provider IS NULL OR provider IN
         ('upload', 'obs', 'veo', 'vizard', 'adobe_express', 'pexels', 'render', 'tts',
          'localclip'));

-- Partial: the interesting rows are the ones that carry a provider, and the index should not
-- grow with the rows that do not.
CREATE INDEX IF NOT EXISTS idx_media_assets_provider
  ON media_assets (org_id, provider, created_at DESC) WHERE provider IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- creative_sessions -- one operator action, across any provider
-- ---------------------------------------------------------------------------------------------
-- Provenance and history, not a second state machine. The authoritative status of a Vizard
-- submission is `vizard_projects.status`; this row records that the submission happened, who
-- asked for it, which campaign it served and what it was configured with, so the dashboard's
-- history is one query over one table instead of a union over four.
--
-- `campaign_id` is `video_projects(id)`, because that is what a campaign is in this schema: the
-- existing pipeline's unit, already grouping a script, a voiceover, b-roll, a render and shorts.
-- ON DELETE SET NULL rather than CASCADE -- deleting a campaign must not delete the record of
-- what was bought from a provider.
CREATE TABLE IF NOT EXISTS creative_sessions (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  campaign_id   BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  user_id       BIGINT REFERENCES users(id),
  source_type   TEXT NOT NULL
                CHECK (source_type IN ('obs_recording', 'veo_generation', 'vizard_clipping',
                                       'adobe_design', 'ffmpeg_composition', 'upload')),
  provider      TEXT NOT NULL
                CHECK (provider IN ('obs', 'veo', 'vizard', 'adobe_express', 'ffmpeg',
                                    'upload')),
  status        TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'queued', 'active', 'completed',
                                  'partially_completed', 'failed', 'cancelled')),
  -- What the operator chose. Rendered on the history page and used to repeat a session.
  configuration JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- Pointer to the owning feature row, so the history page can link to the live state without
  -- a polymorphic foreign key. Checked by the application, not the schema: a real FK would need
  -- one nullable column per provider and a CHECK to keep them exclusive, which buys nothing
  -- here because this table is never the thing a worker claims.
  reference_id  BIGINT,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_creative_sessions_org
  ON creative_sessions (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_creative_sessions_campaign
  ON creative_sessions (campaign_id) WHERE campaign_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_creative_sessions_provider
  ON creative_sessions (org_id, provider, status);

-- ---------------------------------------------------------------------------------------------
-- obs_enrolment_codes -- one-time, short-lived, burned on use
-- ---------------------------------------------------------------------------------------------
-- An admin mints a code and reads it once; the agent redeems it for a device token. The code is
-- the only secret that crosses from a browser to a workstation by hand, which is why it expires
-- in minutes and cannot be redeemed twice.
CREATE TABLE IF NOT EXISTS obs_enrolment_codes (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  -- SHA-256 of the code. Unique, so redemption is a single indexed lookup and two codes cannot
  -- collide. The code itself is never stored.
  code_hash   TEXT NOT NULL UNIQUE,
  created_by  BIGINT NOT NULL REFERENCES users(id),
  label       TEXT NOT NULL DEFAULT '',
  expires_at  TIMESTAMPTZ NOT NULL,
  -- Set when an agent redeems it. A non-NULL value makes the code dead, which is enforced in
  -- the redemption UPDATE's WHERE clause rather than by deleting the row: an operator needs to
  -- see that a code was used, and by what.
  redeemed_at TIMESTAMPTZ,
  redeemed_by_device BIGINT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_obs_codes_live
  ON obs_enrolment_codes (org_id, expires_at) WHERE redeemed_at IS NULL;

-- ---------------------------------------------------------------------------------------------
-- obs_devices -- an enrolled workstation
-- ---------------------------------------------------------------------------------------------
-- The state machine, and what moves a row between states:
--
--   pending    the agent redeemed a code; an admin has not approved it yet. It may heartbeat
--              and read its own status, and it receives no commands.
--   approved   an admin approved it. Commands are dispatched to it.
--   offline    approved, but its last heartbeat is older than the offline threshold. A display
--              state written by the sweep, not a refusal: the device may come back.
--   revoked    an admin revoked it. Every authenticated lookup filters it out.
--
-- `pending` as its own state rather than a boolean is what makes "a stranger ran the agent
-- against our domain" a visible row an admin declines, instead of either a silent grant or a
-- lost enrolment.
CREATE TABLE IF NOT EXISTS obs_devices (
  id               BIGSERIAL PRIMARY KEY,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  registered_by    BIGINT REFERENCES users(id),
  device_name      TEXT NOT NULL,
  operating_system TEXT NOT NULL DEFAULT '',
  agent_version    TEXT NOT NULL DEFAULT '',
  device_status    TEXT NOT NULL DEFAULT 'pending'
                   CHECK (device_status IN ('pending', 'approved', 'offline', 'revoked')),
  -- SHA-256 of the bearer token the agent presents. Unique so authentication is one indexed
  -- lookup. Rotated on heartbeat when the token nears expiry, which replaces this value.
  token_hash       TEXT UNIQUE,
  token_expires_at TIMESTAMPTZ,
  -- Scenes this device may be asked to switch to. An empty array means scene switching is not
  -- permitted at all, which is the default: the server cannot name a scene an admin has not
  -- authorised, so a compromised server cannot make the agent change what is being captured.
  authorised_scenes TEXT[] NOT NULL DEFAULT '{}',
  -- Last reported OBS state, for the dashboard. A cache of what the agent said, never a
  -- credential: the OBS WebSocket password has no column in this schema.
  obs_connected    BOOLEAN NOT NULL DEFAULT false,
  obs_version      TEXT NOT NULL DEFAULT '',
  last_seen_at     TIMESTAMPTZ,
  approved_at      TIMESTAMPTZ,
  approved_by      BIGINT REFERENCES users(id),
  revoked_at       TIMESTAMPTZ,
  revoked_by       BIGINT REFERENCES users(id),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_obs_devices_org
  ON obs_devices (org_id, created_at DESC);
-- The authentication lookup: a live device by token digest.
CREATE INDEX IF NOT EXISTS idx_obs_devices_live
  ON obs_devices (token_hash) WHERE revoked_at IS NULL;

ALTER TABLE obs_enrolment_codes DROP CONSTRAINT IF EXISTS obs_codes_device;
ALTER TABLE obs_enrolment_codes ADD CONSTRAINT obs_codes_device
  FOREIGN KEY (redeemed_by_device) REFERENCES obs_devices(id) ON DELETE SET NULL;

-- ---------------------------------------------------------------------------------------------
-- obs_commands -- the allow-listed, per-device command queue
-- ---------------------------------------------------------------------------------------------
-- Deliberately not `jobs`. The consumer is an off-host process that polls over HTTPS, not a
-- worker that claims rows in PostgreSQL, and the lease semantics differ: a command whose agent
-- went offline should expire quickly and visibly, not be retried by a second worker that cannot
-- reach that operator's OBS either.
--
-- `operation` is a closed vocabulary in the schema as well as in the application, so a bug that
-- tried to dispatch an arbitrary obs-websocket request name is an insert that fails. The agent
-- carries its own independent copy of the same list; two copies of one small list is the point,
-- because the second is the one that holds when the first is wrong.
CREATE TABLE IF NOT EXISTS obs_commands (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  device_id    BIGINT NOT NULL REFERENCES obs_devices(id) ON DELETE CASCADE,
  recording_id BIGINT,
  requested_by BIGINT REFERENCES users(id),
  operation    TEXT NOT NULL
               CHECK (operation IN ('status', 'start', 'stop', 'pause', 'resume',
                                    'list_scenes', 'switch_scene', 'connect', 'disconnect')),
  -- Arguments for the operation, validated by the application before insert. Only
  -- `switch_scene` reads anything from here, and only a scene name already in
  -- obs_devices.authorised_scenes.
  arguments    JSONB NOT NULL DEFAULT '{}'::jsonb,
  status       TEXT NOT NULL DEFAULT 'queued'
               CHECK (status IN ('queued', 'dispatched', 'completed', 'failed', 'expired')),
  -- What the agent reported. Never a credential: the agent sends OBS state, not its
  -- configuration.
  result       JSONB,
  error        TEXT,
  expires_at   TIMESTAMPTZ NOT NULL,
  dispatched_at TIMESTAMPTZ,
  completed_at TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The agent's claim query: this device's queued commands, oldest first.
CREATE INDEX IF NOT EXISTS idx_obs_commands_claimable
  ON obs_commands (device_id, created_at) WHERE status = 'queued';
CREATE INDEX IF NOT EXISTS idx_obs_commands_org
  ON obs_commands (org_id, created_at DESC);
-- The sweep's query: anything still in flight past its expiry.
CREATE INDEX IF NOT EXISTS idx_obs_commands_stale
  ON obs_commands (expires_at) WHERE status IN ('queued', 'dispatched');

-- ---------------------------------------------------------------------------------------------
-- obs_recordings -- one recording session on one device
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS obs_recordings (
  id                  BIGSERIAL PRIMARY KEY,
  org_id              BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  device_id           BIGINT REFERENCES obs_devices(id) ON DELETE SET NULL,
  campaign_id         BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  session_id          BIGINT REFERENCES creative_sessions(id) ON DELETE SET NULL,
  user_id             BIGINT REFERENCES users(id),
  -- Set when the upload completes and the asset is registered. ON DELETE SET NULL, not CASCADE:
  -- the record that a recording was made outlives a deleted asset row.
  media_asset_id      BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  -- Which of the eight presets the operator chose, for the history page. Free text rather than
  -- a CHECK, because the preset list is application configuration an operator may extend and a
  -- migration should not be the cost of adding a ninth.
  template_key        TEXT NOT NULL DEFAULT '',
  title               TEXT NOT NULL DEFAULT '',
  scene_name          TEXT NOT NULL DEFAULT '',
  -- The file OBS reported writing. A path on the operator's machine, stored for reconciliation
  -- and never used to open anything on the server.
  source_path         TEXT NOT NULL DEFAULT '',
  recording_started_at TIMESTAMPTZ,
  recording_ended_at   TIMESTAMPTZ,
  duration_seconds    NUMERIC(10, 3),
  recording_status    TEXT NOT NULL DEFAULT 'pending'
                      CHECK (recording_status IN ('pending', 'recording', 'paused', 'stopped',
                                                  'uploading', 'stored', 'failed',
                                                  'cancelled')),
  metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
  last_error          TEXT,
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_obs_recordings_org
  ON obs_recordings (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_obs_recordings_device
  ON obs_recordings (device_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_obs_recordings_campaign
  ON obs_recordings (campaign_id) WHERE campaign_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_obs_recordings_active
  ON obs_recordings (org_id, recording_status)
  WHERE recording_status IN ('pending', 'recording', 'paused', 'uploading');

ALTER TABLE obs_commands DROP CONSTRAINT IF EXISTS obs_commands_recording;
ALTER TABLE obs_commands ADD CONSTRAINT obs_commands_recording
  FOREIGN KEY (recording_id) REFERENCES obs_recordings(id) ON DELETE SET NULL;

-- ---------------------------------------------------------------------------------------------
-- obs_upload_sessions -- resumable, digest-verified, chunked upload
-- ---------------------------------------------------------------------------------------------
-- An OBS recording is routinely larger than MEDIA_MAX_UPLOAD_BYTES and a single POST of several
-- gigabytes over a domestic uplink will fail. This table is the state that makes a retry resume
-- rather than restart: `received_bytes` is the watermark, chunks are appended in order, and a
-- re-sent chunk below the watermark is acknowledged without being written again.
--
-- The security properties are unchanged from a browser upload, because completion hands the
-- reassembled file to `storage.save_path` -- the same extension allow-list, magic-byte check,
-- SHA-256 and size ceiling, in one pass. What differs is the ceiling: it is passed explicitly
-- from OBS_MAX_UPLOAD_BYTES so that accommodating a 4 GB recording does not raise the limit on
-- every upload form in the application.
--
-- `sha256` is declared by the agent up front and verified at completion. A mismatch fails the
-- session and discards the staged file; it never reaches storage. That is also what makes
-- duplicate detection free: the digest is known before a byte is transferred, so a recording
-- already in the library is answered with its existing asset in one request.
CREATE TABLE IF NOT EXISTS obs_upload_sessions (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  device_id      BIGINT NOT NULL REFERENCES obs_devices(id) ON DELETE CASCADE,
  recording_id   BIGINT REFERENCES obs_recordings(id) ON DELETE CASCADE,
  filename       TEXT NOT NULL,
  declared_bytes BIGINT NOT NULL CHECK (declared_bytes > 0),
  -- Lowercase hex SHA-256 of the whole file, declared by the agent. 64 characters, enforced,
  -- because a short value here would make the completion comparison trivially satisfiable.
  sha256         TEXT NOT NULL CHECK (char_length(sha256) = 64),
  chunk_bytes    INTEGER NOT NULL CHECK (chunk_bytes > 0),
  received_bytes BIGINT NOT NULL DEFAULT 0 CHECK (received_bytes >= 0),
  next_index     INTEGER NOT NULL DEFAULT 0 CHECK (next_index >= 0),
  status         TEXT NOT NULL DEFAULT 'open'
                 CHECK (status IN ('open', 'completing', 'completed', 'failed', 'expired')),
  -- Where the partial file is being assembled. Derived from the session id by the application,
  -- never from a client-supplied name.
  staging_path   TEXT NOT NULL DEFAULT '',
  media_asset_id BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  last_error     TEXT,
  expires_at     TIMESTAMPTZ NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  completed_at   TIMESTAMPTZ
);

-- One live upload per recording, so two agent instances cannot stage the same file twice.
CREATE UNIQUE INDEX IF NOT EXISTS uq_obs_upload_live
  ON obs_upload_sessions (recording_id)
  WHERE status IN ('open', 'completing') AND recording_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_obs_uploads_org
  ON obs_upload_sessions (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_obs_uploads_stale
  ON obs_upload_sessions (expires_at) WHERE status IN ('open', 'completing');

-- ---------------------------------------------------------------------------------------------
-- vizard_projects -- one provider project, one billable submission
-- ---------------------------------------------------------------------------------------------
-- The state machine, and what moves a row between states:
--
--   draft               created, nothing sent, nothing billable
--   queued              the operator authorised submission; a job is enqueued
--   submitted           a worker claimed the row with a conditional UPDATE and is calling the
--                       provider. Money may be spent in this window and no project id is known
--                       yet, which is why it is its own state -- a worker that dies here leaves
--                       a row that must NOT be resubmitted blindly.
--   processing          the provider accepted it; external_project_id is set and polling resumes
--   retrieving          the provider reported clips; they are being downloaded and stored
--   completed           every clip is in the media library
--   partially_completed some clips stored, some could not be retrieved. A real outcome, not an
--                       error state: the stored clips were paid for and are usable.
--   failed              the provider failed in a way a retry will not fix, or attempts ran out
--   blocked             configuration, a forbidden instruction, or a budget ceiling. Needs a
--                       person; never retried automatically.
--   cancelled           an operator stopped it
CREATE TABLE IF NOT EXISTS vizard_projects (
  id                     BIGSERIAL PRIMARY KEY,
  org_id                 BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  campaign_id            BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  session_id             BIGINT REFERENCES creative_sessions(id) ON DELETE SET NULL,
  -- The library video submitted for clipping. ON DELETE SET NULL, not CASCADE: the record of a
  -- paid submission outlives the deletion of its source row.
  source_media_asset_id  BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  -- Every billable request is traceable to a person. NOT NULL, as 018 does for the same reason:
  -- a submission with no requester would be a charge nobody authorised.
  requested_by           BIGINT NOT NULL REFERENCES users(id),
  provider               TEXT NOT NULL DEFAULT 'vizard',
  -- The provider's project id, as a string: the API documents it as an int in one place and a
  -- string in another, and the only thing this column is used for is equality and display.
  external_project_id    TEXT,
  status                 TEXT NOT NULL DEFAULT 'draft'
                         CHECK (status IN ('draft', 'queued', 'submitted', 'processing',
                                           'retrieving', 'completed', 'partially_completed',
                                           'failed', 'blocked', 'cancelled')),
  mode                   TEXT NOT NULL DEFAULT 'clipping'
                         CHECK (mode IN ('clipping', 'editing')),
  -- Spoken language code sent as `lang`.
  language               TEXT NOT NULL DEFAULT 'en',
  -- Everything the operator chose, in the provider's own vocabulary: preferLength, ratioOfClip,
  -- subtitleSwitch, headlineSwitch, removeSilenceSwitch, maxClipNumber, keywords, clipModel.
  -- Stored so a retry resubmits the request the operator approved rather than today's defaults.
  configuration          JSONB NOT NULL DEFAULT '{}'::jsonb,
  source_duration_seconds NUMERIC(10, 3),
  submitted_duration_seconds NUMERIC(10, 3),
  -- Provider-reported usage: credits, minutes, clip counts. Whatever the API actually returns,
  -- unmodified, so a later reconciliation reads what the provider said rather than our summary.
  usage_metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
  clips_expected         INTEGER,
  clips_stored           INTEGER NOT NULL DEFAULT 0 CHECK (clips_stored >= 0),
  -- NULL means no per-minute rate is configured, not that clipping is free. See the header.
  estimated_cost_usd     NUMERIC(12, 4),
  -- Written only from a reconciled invoice or a provider-reported figure. Never from an estimate.
  confirmed_cost_usd     NUMERIC(12, 4),
  -- Polls so far. The poll job's idempotency key carries this, so a repeated tick re-derives a
  -- key that already exists and enqueues nothing instead of starting a second chain.
  poll_count             INTEGER NOT NULL DEFAULT 0 CHECK (poll_count >= 0),
  provider_code          INTEGER,
  error                  TEXT,
  created_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
  submitted_at           TIMESTAMPTZ,
  completed_at           TIMESTAMPTZ
);

-- One row per provider project. This is the guard that stops a retrieval bug registering two
-- sets of clips for one submission, and it is partial because a row has no external id until it
-- has been accepted.
CREATE UNIQUE INDEX IF NOT EXISTS uq_vizard_projects_external
  ON vizard_projects (org_id, external_project_id) WHERE external_project_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_vizard_projects_org
  ON vizard_projects (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_vizard_projects_active
  ON vizard_projects (org_id, status)
  WHERE status IN ('queued', 'submitted', 'processing', 'retrieving');
CREATE INDEX IF NOT EXISTS idx_vizard_projects_campaign
  ON vizard_projects (campaign_id) WHERE campaign_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- vizard_clips -- one returned clip, one stored asset
-- ---------------------------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS vizard_clips (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  vizard_project_id  BIGINT NOT NULL REFERENCES vizard_projects(id) ON DELETE CASCADE,
  media_asset_id     BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  -- The provider's clip id. Unique within a project, so a repeated retrieval updates the row it
  -- already wrote instead of inserting a duplicate.
  external_clip_id   TEXT NOT NULL,
  title              TEXT NOT NULL DEFAULT '',
  duration_seconds   NUMERIC(10, 3),
  aspect_ratio       TEXT NOT NULL DEFAULT '',
  -- Transcript, viral score and the provider's reasoning. Held as the provider returned it;
  -- nothing in this application presents a viral score as a performance claim about VyomQuant.
  captions_metadata  JSONB NOT NULL DEFAULT '{}'::jsonb,
  status             TEXT NOT NULL DEFAULT 'reported'
                     CHECK (status IN ('reported', 'downloading', 'stored', 'failed',
                                       'skipped')),
  metadata           JSONB NOT NULL DEFAULT '{}'::jsonb,
  last_error         TEXT,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  stored_at          TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_vizard_clips_external
  ON vizard_clips (vizard_project_id, external_clip_id);
CREATE INDEX IF NOT EXISTS idx_vizard_clips_project
  ON vizard_clips (vizard_project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_vizard_clips_org
  ON vizard_clips (org_id, created_at DESC);

-- ---------------------------------------------------------------------------------------------
-- adobe_express_sessions -- a design, however it was made
-- ---------------------------------------------------------------------------------------------
-- One table for both paths, deliberately. Until Adobe grants business approval the only path is
-- manual -- an operator designs in Express, exports, and uploads the file -- and when the Embed
-- SDK is approved it writes the same row with the same statuses. Nothing downstream has to know
-- which path produced a design, which is what makes the approval landing a configuration change
-- rather than a migration.
--
-- Only design *references* and metadata are stored. No Adobe account credential, token or
-- technical-account key has a column here; those are environment configuration read
-- server-side.
CREATE TABLE IF NOT EXISTS adobe_express_sessions (
  id                        BIGSERIAL PRIMARY KEY,
  org_id                    BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  campaign_id               BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  session_id                BIGINT REFERENCES creative_sessions(id) ON DELETE SET NULL,
  user_id                   BIGINT REFERENCES users(id),
  -- Adobe's identifier or share URL for the design, when there is one. A manual import may have
  -- none, which is why it is nullable.
  external_design_reference TEXT,
  design_kind               TEXT NOT NULL DEFAULT 'social_post'
                            CHECK (design_kind IN ('social_post', 'youtube_thumbnail',
                                                   'instagram_carousel', 'linkedin_graphic',
                                                   'poster', 'banner', 'cover', 'other')),
  -- How the design reached us. 'manual' is the only value reachable before Adobe approval, and
  -- the dashboard says so rather than implying otherwise.
  origin_path               TEXT NOT NULL DEFAULT 'manual'
                            CHECK (origin_path IN ('manual', 'embed_sdk', 'express_api')),
  session_status            TEXT NOT NULL DEFAULT 'draft'
                            CHECK (session_status IN ('draft', 'editing', 'exported',
                                                      'imported', 'failed', 'cancelled')),
  media_asset_id            BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  brief                     TEXT NOT NULL DEFAULT '',
  metadata                  JSONB NOT NULL DEFAULT '{}'::jsonb,
  last_error                TEXT,
  created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_adobe_sessions_org
  ON adobe_express_sessions (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_adobe_sessions_campaign
  ON adobe_express_sessions (campaign_id) WHERE campaign_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- adobe_brand_kits -- one editable kit per organisation
-- ---------------------------------------------------------------------------------------------
-- Asset references inside `kit` are `media_assets` ids, so the kit cannot hold an invented logo:
-- it can only point at a file an operator already approved into the library. The nine sections
-- the requirement names live inside the JSONB rather than as columns, because they are a design
-- vocabulary an operator edits, not a schema other code queries.
CREATE TABLE IF NOT EXISTS adobe_brand_kits (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  name       TEXT NOT NULL DEFAULT 'VyomQuant',
  kit        JSONB NOT NULL DEFAULT '{}'::jsonb,
  is_default BOOLEAN NOT NULL DEFAULT true,
  updated_by BIGINT REFERENCES users(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One default kit per organisation.
CREATE UNIQUE INDEX IF NOT EXISTS uq_adobe_brand_kit_default
  ON adobe_brand_kits (org_id) WHERE is_default;

-- ---------------------------------------------------------------------------------------------
-- creative_provider_usage -- the three-valued cost ledger
-- ---------------------------------------------------------------------------------------------
-- One row per billable or metered operation, across every creative provider. Append-only by
-- convention: a correction is a new row, because this is the trail an operator reconciles an
-- invoice against and a mutable ledger is not a trail.
--
-- The three money columns are not redundant. `units_consumed` is measured and always present.
-- `estimated_cost` is our arithmetic and is NULL when no rate is configured. `confirmed_cost` is
-- someone else's arithmetic and is NULL until a human puts it there. Collapsing them would make
-- "we do not know" indistinguishable from "it was free".
CREATE TABLE IF NOT EXISTS creative_provider_usage (
  id                BIGSERIAL PRIMARY KEY,
  org_id            BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  campaign_id       BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  session_id        BIGINT REFERENCES creative_sessions(id) ON DELETE SET NULL,
  actor_id          BIGINT REFERENCES users(id),
  provider          TEXT NOT NULL
                    CHECK (provider IN ('veo', 'vizard', 'adobe_express', 'obs', 'tts',
                                        'storage', 'transfer', 'ffmpeg')),
  model_or_service  TEXT NOT NULL DEFAULT '',
  operation_type    TEXT NOT NULL,
  -- What this row is about, for de-duplication and for linking back: a job idempotency key, a
  -- provider project id, an asset id. Not unique -- a retry legitimately produces a second
  -- usage row, because a second attempt may be a second charge.
  request_reference TEXT NOT NULL DEFAULT '',
  units_consumed    NUMERIC(14, 4),
  -- The unit `units_consumed` is measured in, because "12.5" is meaningless without it and the
  -- providers disagree: Veo bills seconds, Vizard bills account minutes, storage bills bytes.
  unit              TEXT NOT NULL DEFAULT '',
  estimated_cost    NUMERIC(12, 4),
  confirmed_cost    NUMERIC(12, 4),
  currency          TEXT NOT NULL DEFAULT 'USD',
  usage_metadata    JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_creative_usage_org
  ON creative_provider_usage (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_creative_usage_provider
  ON creative_provider_usage (org_id, provider, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_creative_usage_campaign
  ON creative_provider_usage (campaign_id, created_at DESC) WHERE campaign_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- creative_budgets -- ceilings a billable operation is refused against
-- ---------------------------------------------------------------------------------------------
-- A ceiling is only useful if it is checked where refusing is still free, which is before the
-- provider call. One row per (org, provider, campaign); a NULL campaign_id is the
-- organisation-wide default for that provider.
--
-- `enabled` is the provider on/off control requirement 11.3 asks for, and it is here rather than
-- only in the environment so an operator can stop spending without a deploy.
CREATE TABLE IF NOT EXISTS creative_budgets (
  id           BIGSERIAL PRIMARY KEY,
  org_id       BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  campaign_id  BIGINT REFERENCES video_projects(id) ON DELETE CASCADE,
  provider     TEXT NOT NULL
               CHECK (provider IN ('veo', 'vizard', 'adobe_express', 'tts', 'all')),
  monthly_usd  NUMERIC(12, 4) CHECK (monthly_usd IS NULL OR monthly_usd >= 0),
  max_job_usd  NUMERIC(12, 4) CHECK (max_job_usd IS NULL OR max_job_usd >= 0),
  -- Fraction of monthly_usd at which the dashboard warns. 0.8 by default.
  alert_at     NUMERIC(4, 3) NOT NULL DEFAULT 0.8
               CHECK (alert_at > 0 AND alert_at <= 1),
  enabled      BOOLEAN NOT NULL DEFAULT true,
  updated_by   BIGINT REFERENCES users(id),
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One budget per provider per campaign, and one organisation-wide default per provider. Two
-- partial indexes rather than one, because NULL is not equal to NULL in a unique index and the
-- organisation-wide row would otherwise be insertable twice.
CREATE UNIQUE INDEX IF NOT EXISTS uq_creative_budget_campaign
  ON creative_budgets (org_id, provider, campaign_id) WHERE campaign_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_creative_budget_default
  ON creative_budgets (org_id, provider) WHERE campaign_id IS NULL;
