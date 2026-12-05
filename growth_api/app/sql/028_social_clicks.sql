-- v28: clicks that came from a social destination, on their own path.
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup, so each statement is a no-op the second time.
--
-- WHY NOT JUST ADD 'social' TO clicks.kind.
--
-- `clicks` and `attributions` exist to decide who gets paid. `clicks.kind` is
-- CHECK (kind IN ('affiliate','referral')), `attributions` is keyed one row per user email and
-- feeds the commission engine through `affiliates.attribute_signup`, and `scope.py` joins
-- `clicks` to `affiliates` on `code`.
--
-- Adding a third kind would put rows with no affiliate and no referrer into the table the payout
-- engine reads. Every one of those joins and aggregates would then need a predicate excluding
-- them, and the failure mode of forgetting one is a wrong payment -- which is the one class of
-- bug in this application that cannot be fixed by a later deploy.
--
-- So social attribution gets its own table. The cost is that a cross-channel report has to read
-- two tables; the benefit is that a mistake here cannot reach the money. That trade is the right
-- way round.
--
-- WHAT THIS DOES NOT DO.
--
-- It does not attribute a *signup* to a social post. `attributions` is deliberately untouched:
-- one row per user, first touch wins, never overwritten. Tying a registration to a social click
-- means writing to that table, and that is a decision about the money model rather than about
-- analytics. The funnel beyond the click therefore stays unjoined and the analytics page says so
-- rather than implying otherwise.

CREATE TABLE IF NOT EXISTS social_clicks (
  -- The random id handed to the browser as `vq_sclick`, mirroring the `vq_click` the affiliate
  -- path uses. Separate parameter name on purpose: a product endpoint that received one and
  -- looked it up in the other table would silently find nothing.
  id            TEXT PRIMARY KEY,
  org_id        BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  -- The destination the click came from. ON DELETE SET NULL rather than CASCADE: a click is a
  -- historical fact and deleting a destination must not erase the record that it once worked.
  target_id     BIGINT REFERENCES social_platform_targets(id) ON DELETE SET NULL,
  -- Denormalised so a report survives the target being deleted, and so the common grouping
  -- needs no join.
  platform      TEXT NOT NULL DEFAULT '',
  item_id       BIGINT REFERENCES social_content_items(id) ON DELETE SET NULL,
  destination_name TEXT NOT NULL DEFAULT '',
  identity_key  TEXT NOT NULL DEFAULT '',
  -- The UTM values as they arrived, not as they were generated. A link an operator edited by
  -- hand is the interesting case, and recording what was *built* would hide it.
  utm_source    TEXT NOT NULL DEFAULT '',
  utm_medium    TEXT NOT NULL DEFAULT '',
  utm_campaign  TEXT NOT NULL DEFAULT '',
  utm_content   TEXT NOT NULL DEFAULT '',
  utm_term      TEXT NOT NULL DEFAULT '',
  -- Hashed, matching what `affiliates.track` stores. A raw IP is personal data this application
  -- has no reason to keep, and a hash still distinguishes repeat clicks.
  ip_hash       TEXT,
  ua_hash       TEXT,
  created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_social_clicks_target
  ON social_clicks (target_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_clicks_org
  ON social_clicks (org_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_social_clicks_campaign
  ON social_clicks (org_id, utm_campaign, created_at DESC);
