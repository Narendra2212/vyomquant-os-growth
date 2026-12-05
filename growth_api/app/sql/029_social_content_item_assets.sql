-- v29: more than one media asset on a campaign, in a defined order.
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup, so each statement is a no-op the second time.
--
-- WHY A JOIN TABLE AND NOT A SECOND COLUMN.
--
-- `social_content_items.asset_id` is a single nullable reference, and it is read by every
-- connector through `connectors._asset_of`, by `media.py` when it picks a variant, and by the
-- CHECK constraint `social_content_items_one_source` that keeps an item from being an asset and
-- a video project and a draft at once. Widening it to `asset_id_2`, `asset_id_3` would mean
-- touching all of that for a cap of three, and Telegram's album limit is ten.
--
-- So the ordered list lives here, and `asset_id` is kept in step as the *first* asset. That is
-- the property that makes this safe to deploy: a platform that cannot post an album -- which is
-- Discord, Reddit and X as built today -- goes on reading one asset through the path it already
-- reads, and gets the first one rather than nothing or a random one. Nothing has to be taught
-- about this table in order to keep working.
--
-- WHY NO BACKFILL.
--
-- An existing item has `asset_id` set and no rows here. `social.assets_of` treats an empty join
-- table as "the single asset, if there is one", so every item published before this migration
-- behaves exactly as it did. A backfill would write a row per historical item to produce the
-- same answer the fallback already gives, and a migration that rewrites published history to no
-- visible effect is a risk taken for nothing.
CREATE TABLE IF NOT EXISTS social_content_item_assets (
  id         BIGSERIAL PRIMARY KEY,
  org_id     BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  -- CASCADE, unlike `social_content_items.asset_id` which is ON DELETE SET NULL. The difference
  -- is deliberate: this row is not a fact about anything except the item, so deleting the item
  -- should take it, whereas an item must survive its asset being deleted from the library.
  item_id    BIGINT NOT NULL REFERENCES social_content_items(id) ON DELETE CASCADE,
  asset_id   BIGINT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
  -- Position in the album. Dense from 0, written by `social.set_assets`, because Telegram shows
  -- an album in the order the array was sent and an operator who arranged three charts expects
  -- that order.
  ordinal    INT NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  -- The same asset twice in one album is a mistake, not a feature: Telegram would show the same
  -- chart twice. Refusing it in the schema means no caller has to remember.
  CONSTRAINT uq_social_item_assets UNIQUE (item_id, asset_id),
  CONSTRAINT uq_social_item_ordinal UNIQUE (item_id, ordinal)
);
CREATE INDEX IF NOT EXISTS idx_social_item_assets_item
  ON social_content_item_assets (item_id, ordinal);
CREATE INDEX IF NOT EXISTS idx_social_item_assets_asset
  ON social_content_item_assets (asset_id);
