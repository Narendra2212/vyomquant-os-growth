-- v15: centralised publishing -- one reviewable item, one row per destination, immutable
-- approval history, and the organisation's publishing policy.
--
-- Additive and idempotent, as every file here must be: migrate.py executes all of them on every
-- startup, so each statement is a no-op the second time.
--
-- The shape this file establishes, and why it is three tables rather than one:
--
--   social_content_items     the thing being published, once
--   social_platform_targets  what each destination gets, and where that destination stands
--   social_approvals         who decided what, immutably
--
-- The split is not normalisation for its own sake. A destination fails independently -- YouTube
-- accepts the upload and X rejects it for length -- and requirement 4.8 is explicit that a
-- successful publication must stay recorded when a sibling fails. One row with a status column
-- cannot express "published to three, failed on one, still awaiting review on another", which
-- is the normal state of a multi-platform post rather than an edge case.

-- ---------------------------------------------------------------------------------------------
-- organisations: the publishing policy
-- ---------------------------------------------------------------------------------------------
-- Requirement 4.7: approval-required is the default, and any automatic-publishing mode must be
-- explicitly enabled by an authorised administrator. That is a policy, so it lives on the
-- organisation rather than in an environment variable: an env var is a deployment fact that
-- nobody can audit the change of, and this one needs an audit record and a named person.
--
-- Both default to the safe value. `auto_publish_enabled` false means every target waits for a
-- human; `require_second_reviewer` false means the person who prepared an item may approve it,
-- which is the right default for a small team and the wrong one for a regulated channel -- so
-- it is a switch rather than a decision taken here.
ALTER TABLE organisations
  ADD COLUMN IF NOT EXISTS auto_publish_enabled    BOOLEAN NOT NULL DEFAULT false,
  ADD COLUMN IF NOT EXISTS require_second_reviewer BOOLEAN NOT NULL DEFAULT false;

ALTER TABLE organisations ALTER COLUMN auto_publish_enabled    SET DEFAULT false;
ALTER TABLE organisations ALTER COLUMN require_second_reviewer SET DEFAULT false;
UPDATE organisations SET auto_publish_enabled    = false WHERE auto_publish_enabled    IS NULL;
UPDATE organisations SET require_second_reviewer = false WHERE require_second_reviewer IS NULL;
ALTER TABLE organisations ALTER COLUMN auto_publish_enabled    SET NOT NULL;
ALTER TABLE organisations ALTER COLUMN require_second_reviewer SET NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- social_accounts -- the connected destinations
-- ---------------------------------------------------------------------------------------------
-- A row per (organisation, platform, account). Present with no rows is the normal state until
-- OAuth is built, and the dashboard reads this table to say "not connected" rather than
-- offering a publish button that cannot work.
--
-- The refresh token is stored encrypted, in `token_ciphertext`, and there is deliberately no
-- plaintext column for one to be written to by accident. The notebook this work came from
-- pickled OAuth credentials to `token.pickle`; unpickling executes arbitrary code in the
-- pickle, and the file is an unencrypted refresh token on disk. Neither property is carried
-- over.
CREATE TABLE IF NOT EXISTS social_accounts (
  id               BIGSERIAL PRIMARY KEY,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  platform         TEXT NOT NULL,
  -- The platform's own identifier for the account: a YouTube channel id, an Instagram business
  -- account id, a Telegram channel username. Unique per platform per organisation, so
  -- reconnecting the same account updates the row instead of creating a second one that would
  -- then race it for the token.
  external_id      TEXT NOT NULL,
  display_name     TEXT NOT NULL DEFAULT '',
  status           TEXT NOT NULL DEFAULT 'connected'
                   CHECK (status IN ('connected', 'needs_reauth', 'disconnected', 'revoked')),
  -- Fernet ciphertext over the refresh token. NULL for a platform that authenticates with a
  -- long-lived environment credential instead of a per-account token -- a Telegram bot token is
  -- an environment variable, so a Telegram row holds no secret of its own.
  token_ciphertext TEXT,
  token_expires_at TIMESTAMPTZ,
  -- The permissions the token actually carries, as the platform reported them. Recorded because
  -- requirement 4.9 asks for a useful explanation when an account lacks the permission for a
  -- content type, and that explanation is only possible if the granted scopes were kept.
  scopes           TEXT[] NOT NULL DEFAULT '{}',
  last_checked_at  TIMESTAMPTZ,
  last_error       TEXT,
  connected_by     BIGINT REFERENCES users(id),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_social_accounts_account
  ON social_accounts (org_id, platform, external_id);
CREATE INDEX IF NOT EXISTS idx_social_accounts_org ON social_accounts (org_id, platform, status);

-- ---------------------------------------------------------------------------------------------
-- social_content_items -- the thing being published
-- ---------------------------------------------------------------------------------------------
-- One row per "this goes out", whatever it was made from: an uploaded asset, a video project,
-- or an existing content draft from the studio. The three source columns are nullable and at
-- most one is set; a CHECK enforces that, because an item sourced from two places has no
-- answer to "what am I previewing".
--
-- `status` is the *workflow* stage and nothing else. The publication outcome -- published,
-- partially published, failed -- is derived from the target rows and is not stored here. That
-- is the same judgement `tasks` makes about overdue, for the same reason: a stored rollup needs
-- a writer, and a writer that marks an item 'published' while a target is still retrying is
-- lying about something a reviewer is about to act on. `publishing.rollup()` computes it.
CREATE TABLE IF NOT EXISTS social_content_items (
  id               BIGSERIAL PRIMARY KEY,
  org_id           BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  title            TEXT NOT NULL DEFAULT '',
  -- The shared body the per-platform text is derived from, and what the compliance gate runs
  -- over before anything can be approved.
  body             TEXT NOT NULL DEFAULT '',
  asset_id         BIGINT REFERENCES media_assets(id) ON DELETE SET NULL,
  video_project_id BIGINT REFERENCES video_projects(id) ON DELETE SET NULL,
  draft_id         BIGINT REFERENCES drafts(id) ON DELETE SET NULL,
  status           TEXT NOT NULL DEFAULT 'preparing'
                   CHECK (status IN ('preparing', 'awaiting_review', 'changes_requested',
                                     'approved', 'scheduled', 'publishing', 'complete',
                                     'cancelled')),
  -- The compliance gate's full result over `body`, stored rather than recomputed so a reviewer
  -- sees the rule that fired and the text that fired it -- the same structure /approvals and
  -- /admin/studio already render for a draft.
  compliance       JSONB,
  scheduled_at     TIMESTAMPTZ,
  created_by       BIGINT REFERENCES users(id),
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT social_content_items_one_source CHECK (
    (asset_id IS NOT NULL)::int + (video_project_id IS NOT NULL)::int
      + (draft_id IS NOT NULL)::int <= 1)
);

CREATE INDEX IF NOT EXISTS idx_social_items_org
  ON social_content_items (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_items_queue
  ON social_content_items (org_id, status)
  WHERE status IN ('preparing', 'awaiting_review', 'changes_requested', 'approved', 'scheduled');
CREATE INDEX IF NOT EXISTS idx_social_items_asset ON social_content_items (asset_id);

-- ---------------------------------------------------------------------------------------------
-- social_platform_targets -- one destination's copy, state and result
-- ---------------------------------------------------------------------------------------------
-- The row the reviewer approves. Per-platform metadata lives here rather than on the item,
-- because requirement 4.3 is explicit that identical metadata does not work across platforms --
-- a 280-character post and a 5000-character YouTube description are different texts, not one
-- text truncated.
CREATE TABLE IF NOT EXISTS social_platform_targets (
  id             BIGSERIAL PRIMARY KEY,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  item_id        BIGINT NOT NULL REFERENCES social_content_items(id) ON DELETE CASCADE,
  platform       TEXT NOT NULL,
  -- Which connected account this goes to. Nullable because a target is prepared and reviewed
  -- before an account is necessarily connected -- that is the whole point of being able to
  -- review without credentials -- and the publish step refuses when it is still null.
  account_id     BIGINT REFERENCES social_accounts(id) ON DELETE SET NULL,
  status         TEXT NOT NULL DEFAULT 'processing'
                 CHECK (status IN ('processing', 'conversion_failed', 'draft',
                                   'awaiting_review', 'changes_requested', 'approved',
                                   'scheduled', 'publishing', 'published', 'failed',
                                   'cancelled')),
  -- Whether the pre-publication state is a draft the *platform* stores, or one only Growth OS
  -- holds. Requirement 4.6 forbids presenting the second as the first, so this is a column the
  -- UI reads rather than an assumption: 'internal' until a connector reports otherwise.
  draft_kind     TEXT NOT NULL DEFAULT 'internal'
                 CHECK (draft_kind IN ('internal', 'native')),
  -- The platform's identifier for the native draft, when there is one. A YouTube private upload
  -- lands here as the video id, which is what makes the later visibility change addressable.
  native_draft_id TEXT,
  -- Per-platform text and metadata. Separate columns rather than one JSONB blob because the
  -- metadata editor validates each against the platform's own limit, and a validator that has
  -- to reach into a blob by key is a validator that silently passes when the key is misspelled.
  title          TEXT NOT NULL DEFAULT '',
  body           TEXT NOT NULL DEFAULT '',
  tags           TEXT[] NOT NULL DEFAULT '{}',
  -- Anything genuinely platform-shaped: a subreddit, a YouTube category, a visibility choice.
  -- JSONB here is correct because the set differs per platform and no validator is shared.
  options        JSONB NOT NULL DEFAULT '{}'::jsonb,
  -- The rendition this target publishes. Null while conversion is still running.
  variant_id     BIGINT REFERENCES media_variants(id) ON DELETE SET NULL,
  thumbnail_variant_id BIGINT REFERENCES media_variants(id) ON DELETE SET NULL,
  scheduled_at   TIMESTAMPTZ,
  -- Set when the platform confirms. Requirement 4.9: no publishing operation counts as
  -- successful until the platform says so, which is why this is written from a connector's
  -- response and never optimistically before the call.
  published_at   TIMESTAMPTZ,
  external_post_id TEXT,
  external_url   TEXT,
  attempts       INTEGER NOT NULL DEFAULT 0,
  last_error     TEXT,
  -- Why this destination cannot proceed, in the platform's own terms. Carries the planner's
  -- refusal for a conversion that was ruled out, so 'conversion_failed' renders as an
  -- explanation rather than a red cross.
  note           TEXT NOT NULL DEFAULT '',
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One target per destination per item: the duplicate-publication guard at the data layer, so
-- whatever a retry or a double-submitted form does, there is one row per place to publish.
--
-- The index that enforces it lives in 023, not here, and is
-- UNIQUE (item_id, platform, COALESCE(destination_id, 0)).
--
-- It moved because this file's version was UNIQUE (item_id, platform), which made the unit of
-- destination the *platform* and allowed one item exactly one Telegram channel, one subreddit and
-- one Discord channel. 023 adds `social_destinations` and lets one item reach many places on one
-- platform, which is what a campaign to four Telegram channels or three subreddits actually is.
--
-- The line that used to create `uq_social_targets_platform` is deliberately gone rather than
-- commented out and left runnable. migrate.py re-executes every file in this directory on every
-- startup; once a second destination exists for one item and platform, recreating that index
-- would raise on a duplicate key and take the application down at boot.
CREATE INDEX IF NOT EXISTS idx_social_targets_item ON social_platform_targets (item_id);
CREATE INDEX IF NOT EXISTS idx_social_targets_queue
  ON social_platform_targets (org_id, status, scheduled_at)
  WHERE status IN ('approved', 'scheduled', 'publishing');

-- The idempotency key a publish attempt carries to the platform, where the platform supports
-- one. Unique so two jobs cannot both claim the right to publish the same target, which is the
-- requirement's "do not create duplicate posts when retrying".
CREATE UNIQUE INDEX IF NOT EXISTS uq_social_targets_external_post
  ON social_platform_targets (platform, external_post_id)
  WHERE external_post_id IS NOT NULL;

-- ---------------------------------------------------------------------------------------------
-- social_approvals -- the immutable decision record
-- ---------------------------------------------------------------------------------------------
-- Append-only. Nothing in the application updates or deletes a row here, which is what makes
-- requirement 4.9's "content approval audit history" a property of the code rather than a
-- policy. A target row carries its current status; this carries how it got there and who is
-- answerable.
--
-- `target_id` is nullable: a bulk approval is one decision over an item, and recording it as N
-- indistinguishable per-target rows would lose the fact that one person approved everything at
-- once after reviewing it once. The bulk row has a null target and the per-target rows reference
-- it through `bulk_of`, so both questions -- "who approved this destination" and "was this
-- reviewed individually" -- have answers.
CREATE TABLE IF NOT EXISTS social_approvals (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  item_id    BIGINT NOT NULL REFERENCES social_content_items(id) ON DELETE CASCADE,
  target_id  BIGINT REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  decision   TEXT NOT NULL CHECK (decision IN ('submitted', 'approved', 'rejected',
                                               'changes_requested', 'scheduled', 'cancelled',
                                               'published', 'failed', 'retried')),
  mode       TEXT NOT NULL DEFAULT 'individual' CHECK (mode IN ('individual', 'bulk', 'system')),
  bulk_of    BIGINT REFERENCES social_approvals(id) ON DELETE SET NULL,
  actor_id   BIGINT REFERENCES users(id),
  note       TEXT NOT NULL DEFAULT '',
  at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_social_approvals_item ON social_approvals (item_id, at);
CREATE INDEX IF NOT EXISTS idx_social_approvals_target ON social_approvals (target_id, at);
