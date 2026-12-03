-- v23: many destinations per platform, the per-post provider record, and account health.
--
-- Additive and idempotent, as every file here must be: migrate.py executes all of them on every
-- startup, so each statement is a no-op the second time.
--
-- WHY THIS FILE EXISTS, AND THE ONE CONSTRAINT IT REPLACES.
--
-- 015 made the destination of a post the *platform*: `uq_social_targets_platform` was
-- UNIQUE (item_id, platform), and `publishing.create_item` inserted with
-- `ON CONFLICT (item_id, platform) DO NOTHING`. One content item could therefore reach exactly
-- one place per platform, which was right while a platform meant one connected account.
--
-- It stopped being right for four reasons that all arrived together:
--
--   * Telegram publishes to several channels and groups from one bot.
--   * Discord publishes to several channels, in several guilds, from one webhook set or bot.
--   * Reddit publishes to several subreddits, each with its own rules, from one account.
--   * The marketing structure uses three identities (vyomquant, vyomquant_tech,
--     vyomquant_algo), so even "one account per platform" is three.
--
-- A campaign that goes to four Telegram channels is still *one* reviewable item -- one body, one
-- compliance result, one approval trail. Modelling it as four items would duplicate the review
-- and lose the fact that one person approved one piece of content, which is precisely what
-- `social_approvals` exists to record. So the item stays single and the *destination* becomes a
-- first-class row.
--
-- The replacement index is UNIQUE (item_id, platform, COALESCE(destination_id, 0)). It keeps the
-- duplicate-publication guard that 015 was built around -- there is still exactly one target row
-- per place a given item publishes to -- while letting that place be a channel rather than a
-- platform. `COALESCE(..., 0)` rather than a plain three-column index because NULLs do not
-- compare equal in a unique index: without it, two targets could both carry a NULL
-- `destination_id` for the same platform and the guard 015 relies on would be silently gone for
-- every pre-existing row.
--
-- 015 no longer creates `uq_social_targets_platform`; the line is removed there with a pointer to
-- this file. That edit is necessary rather than tidy: migrate.py re-runs 015 on every startup,
-- and once a second destination exists for one item and platform, a
-- `CREATE UNIQUE INDEX IF NOT EXISTS uq_social_targets_platform` would raise on a duplicate key
-- and take the application down at boot. The migrations in this directory are declarative and
-- re-executed, not a historical log, so editing the file that states the old rule is how the rule
-- is changed.

-- ---------------------------------------------------------------------------------------------
-- social_destinations -- one place a connected account can publish to
-- ---------------------------------------------------------------------------------------------
-- A `social_accounts` row is the *credential and identity*: this bot, this authorised user, this
-- app registration. A `social_destinations` row is a *place*: this channel, this group, this
-- subreddit, this webhook. One account has many destinations, and the distinction matters
-- because permission is a property of the place, not of the credential -- a bot that is an
-- administrator of one channel and a plain member of another has one token and two very
-- different answers to "can this publish".
CREATE TABLE IF NOT EXISTS social_destinations (
  id                 BIGSERIAL PRIMARY KEY,
  org_id             BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  social_account_id  BIGINT NOT NULL REFERENCES social_accounts(id) ON DELETE CASCADE,
  -- Denormalised from the account so a destination query filters by platform without a join,
  -- and so a mismatch between the two is detectable rather than assumed impossible.
  platform           TEXT NOT NULL,
  -- The platform's own identifier for the place: a Telegram chat id (`@vyomquant` or
  -- `-1001234567890`), a Discord channel id, a subreddit name without the `r/`.
  external_destination_id TEXT NOT NULL,
  destination_name   TEXT NOT NULL DEFAULT '',
  destination_type   TEXT NOT NULL DEFAULT 'channel'
                     CHECK (destination_type IN ('channel', 'group', 'subreddit', 'profile',
                                                 'webhook', 'thread')),
  -- How a publish to this destination is actually carried out. Discord is the reason this is a
  -- column: the same guild channel is reachable by an incoming webhook or by an authorised bot,
  -- and those are different credentials, different permission models and different failure
  -- messages. 'manual' means no authorised automated route exists and the operator exports a
  -- draft -- the Reddit fallback, recorded rather than implied.
  connection_mode    TEXT NOT NULL DEFAULT 'api'
                     CHECK (connection_mode IN ('api', 'webhook', 'bot', 'manual')),
  -- What the platform reported this credential may do *here*. Separate from
  -- `social_accounts.scopes`, which is what the token carries globally: a Discord bot's token
  -- grants SEND_MESSAGES as an OAuth scope while the channel's overwrites still deny it.
  permissions        TEXT[] NOT NULL DEFAULT '{}',
  status             TEXT NOT NULL DEFAULT 'unverified'
                     CHECK (status IN ('active', 'unverified', 'needs_permission', 'disabled',
                                       'revoked')),
  -- Fernet ciphertext over a per-destination secret, via `crypto.py`. This is what a Discord
  -- incoming webhook URL lives in: the URL *is* the credential, there is one per channel, and
  -- Part 18 is explicit that several of them must not be collapsed into one global environment
  -- variable. NULL when the destination's credential belongs to the account instead.
  --
  -- There is deliberately no plaintext column beside it, for the same reason
  -- `social_accounts.token_ciphertext` has none: a nullable plaintext column is a thing an
  -- accidental write lands in.
  secret_ciphertext  TEXT,
  -- ------------------------------------------------------------------------------------------
  -- community governance
  -- ------------------------------------------------------------------------------------------
  -- Reddit is why these are columns rather than a JSONB blob: each one gates a publish, and a
  -- gate that reads an optional key out of a blob passes silently when the key is misspelled.
  -- They apply to any community-shaped destination, which a Discord server also is.
  --
  -- Defaults are the restrictive answer. `promotional_allowed` false means a promotional post is
  -- refused until somebody says otherwise, which is the correct default for a subreddit nobody
  -- has read the rules of yet.
  promotional_allowed BOOLEAN NOT NULL DEFAULT false,
  requires_moderator_approval BOOLEAN NOT NULL DEFAULT false,
  -- Minimum gap between posts here, in hours. 0 means unthrottled. Enforced against
  -- `last_posted_at`, which is why that column is maintained by the publish path.
  min_hours_between_posts INTEGER NOT NULL DEFAULT 0,
  rules_url          TEXT NOT NULL DEFAULT '',
  guidelines         TEXT NOT NULL DEFAULT '',
  -- Content kinds this community accepts, in this application's own vocabulary ('text', 'link',
  -- 'image', 'video'). Empty means nobody has recorded a restriction, which is not the same as
  -- "everything is allowed" and is rendered differently.
  allowed_content_types TEXT[] NOT NULL DEFAULT '{}',
  -- The operator's explicit confirmation that this account is permitted to post here.
  -- Part 4.3: membership of a subreddit is not permission to promote in it, so a destination is
  -- `unverified` until a named person confirms, and the publish path refuses an unconfirmed
  -- promotional post. Recorded as who-and-when rather than a boolean, because "somebody ticked a
  -- box" is not an audit record.
  posting_confirmed_at TIMESTAMPTZ,
  posting_confirmed_by BIGINT REFERENCES users(id),
  last_reviewed_at   TIMESTAMPTZ,
  -- Written by the publish path, read by the frequency gate above and by the dashboard's "last
  -- successful post" column.
  last_posted_at     TIMESTAMPTZ,
  metadata           JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_by         BIGINT REFERENCES users(id),
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per place per organisation. Reconnecting the same channel updates it rather than
-- creating a second row that would then race it for the frequency counter.
CREATE UNIQUE INDEX IF NOT EXISTS uq_social_destinations_place
  ON social_destinations (org_id, platform, external_destination_id);
CREATE INDEX IF NOT EXISTS idx_social_destinations_account
  ON social_destinations (social_account_id, status);
CREATE INDEX IF NOT EXISTS idx_social_destinations_org
  ON social_destinations (org_id, platform, status);

-- ---------------------------------------------------------------------------------------------
-- social_platform_targets: which destination, and the thread it produced
-- ---------------------------------------------------------------------------------------------
-- Nullable, and that is the backward-compatibility story rather than an oversight. Every target
-- 015 created carries NULL here and keeps working exactly as before: `connectors.account_for`
-- resolves the platform's single connected account at publish time, which is what those rows
-- have always relied on. A target created by the multi-destination path names its destination.
ALTER TABLE social_platform_targets
  ADD COLUMN IF NOT EXISTS destination_id BIGINT REFERENCES social_destinations(id)
                                          ON DELETE SET NULL;

-- The replacement duplicate-publication guard. See the header: COALESCE because NULLs do not
-- compare equal, and without it the pre-existing NULL rows would lose the guard entirely.
DROP INDEX IF EXISTS uq_social_targets_platform;
CREATE UNIQUE INDEX IF NOT EXISTS uq_social_targets_destination
  ON social_platform_targets (item_id, platform, COALESCE(destination_id, 0));

CREATE INDEX IF NOT EXISTS idx_social_targets_destination
  ON social_platform_targets (destination_id, status);

-- ---------------------------------------------------------------------------------------------
-- social_platform_post_data -- what the provider actually returned, per post
-- ---------------------------------------------------------------------------------------------
-- `social_platform_targets` carries one `external_post_id` because 015 modelled one target as
-- one post. An X thread is one target and several posts, so the per-post record cannot live on
-- the target row.
--
-- `sequence` is the position in the thread: 0 for a single post or the head of a thread, then
-- 1, 2, 3. The unique index on (target_id, sequence) is what makes thread publishing resumable
-- without duplicating: a retry inserts the posts that are missing and the index refuses the ones
-- already there, so "publish the rest of the thread" needs no state beyond this table.
-- Part 5's "resume only missing posts, never duplicate during a retry", enforced by the schema
-- rather than by the care of the caller.
CREATE TABLE IF NOT EXISTS social_platform_post_data (
  id                  BIGSERIAL PRIMARY KEY,
  org_id              BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  target_id           BIGINT NOT NULL REFERENCES social_platform_targets(id) ON DELETE CASCADE,
  sequence            INTEGER NOT NULL DEFAULT 0,
  -- The idempotency key this application sent, where the platform accepts one. Kept so a
  -- resumed publish can ask the platform about an attempt whose response was lost.
  provider_request_id TEXT NOT NULL DEFAULT '',
  provider_post_id    TEXT NOT NULL DEFAULT '',
  published_url       TEXT NOT NULL DEFAULT '',
  -- The platform's own response, trimmed, for the questions nobody has thought of yet: a
  -- Discord message's channel id, a Telegram message id, a Reddit fullname.
  response_metadata   JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_social_post_data_sequence
  ON social_platform_post_data (target_id, sequence);
CREATE INDEX IF NOT EXISTS idx_social_post_data_target
  ON social_platform_post_data (target_id, sequence);

-- ---------------------------------------------------------------------------------------------
-- social_account_health -- the connection check, over time
-- ---------------------------------------------------------------------------------------------
-- Append-only history rather than a status column on `social_accounts`, which already has
-- `last_checked_at` and `last_error` for the current state. The history is what answers "when
-- did this token start failing", and a token that fails intermittently is invisible in a single
-- overwritten column.
CREATE TABLE IF NOT EXISTS social_account_health (
  id            BIGSERIAL PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  account_id    BIGINT NOT NULL REFERENCES social_accounts(id) ON DELETE CASCADE,
  -- 'unconfigured' is distinct from 'unreachable' on purpose: the first is a missing credential
  -- and the operator's job, the second is the platform being down and nobody's. Part 15's rule
  -- that an unavailable metric must not read as a zero applies to health too.
  health_status TEXT NOT NULL
                CHECK (health_status IN ('healthy', 'degraded', 'unauthorised', 'unreachable',
                                         'unconfigured')),
  detail        TEXT NOT NULL DEFAULT '',
  last_error    TEXT,
  checked_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_social_account_health_account
  ON social_account_health (account_id, checked_at DESC);

-- ---------------------------------------------------------------------------------------------
-- social_accounts: the marketing identity behind an account
-- ---------------------------------------------------------------------------------------------
-- Part 10's three identities (vyomquant, vyomquant_tech, vyomquant_algo). These describe how an
-- account is positioned so the composer can generate content that suits it, and so a reviewer
-- can see that a technical tutorial has been queued to the brand-news account.
--
-- `identity_key` is free text rather than a CHECK over the three current names: the set is a
-- marketing decision that will change, and a schema that has to be migrated to add a fourth
-- brand is a schema that will instead be worked around.
ALTER TABLE social_accounts
  ADD COLUMN IF NOT EXISTS identity_key    TEXT NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS audience        TEXT NOT NULL DEFAULT '',
  ADD COLUMN IF NOT EXISTS content_pillars TEXT[] NOT NULL DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS tone            TEXT NOT NULL DEFAULT '',
  -- ISO weekday numbers, 1 = Monday. Empty means no preference recorded.
  ADD COLUMN IF NOT EXISTS posting_days    INTEGER[] NOT NULL DEFAULT '{}',
  -- Which of the connection modes this account's credential actually is, so the accounts page
  -- can say "incoming webhook" rather than implying an OAuth connection.
  ADD COLUMN IF NOT EXISTS connection_mode TEXT NOT NULL DEFAULT 'api';

CREATE INDEX IF NOT EXISTS idx_social_accounts_identity
  ON social_accounts (org_id, identity_key)
  WHERE identity_key <> '';
