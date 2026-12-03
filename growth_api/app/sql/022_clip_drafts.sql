-- v22: a clip can become a reviewable draft, once.
--
-- Additive and idempotent. One nullable column and one partial unique index; nothing here
-- changes the meaning of a table an earlier migration created.
--
-- (020 is this author's usage view, 021 is the Veo scene-source column from concurrent work on
-- the same tree. Numbers are unique, which `test_creative_pipeline` now asserts.)
--
-- THE GAP.
--
-- `vizard_fetch` stores clips as `media_assets` rows and `vizard_clips` rows, and there it
-- stopped. The clips were in the library and nothing carried them to the approval queue, so the
-- pipeline ended one step short of the thing it exists for: publishing. `creative.py` mentioned
-- `publishing.create_item` in a docstring and never called it.
--
-- WHY A COLUMN RATHER THAN A JSONB KEY IN `metadata`.
--
-- Two reasons, and the second is the one that decides it.
--
-- First, this is a foreign key. The clip detail page joins to the draft to show its approval
-- status, and a join through `metadata->>'content_item_id'` is a text comparison against a
-- bigint with no referential integrity: deleting a draft would leave a dangling id that renders
-- as a broken link.
--
-- Second, it is the duplicate guard. Turning a clip into a draft is an operator action behind a
-- button, and a double click must not produce two drafts of one clip -- each of which would
-- then need separate review and could be separately approved and published, which is how one
-- clip becomes two posts. A partial unique index makes the database refuse the second one, and
-- a JSONB key cannot be indexed uniquely without an expression index that is harder to read
-- and easy to get subtly wrong.
--
-- ON DELETE SET NULL, not CASCADE, in both directions of intent: deleting a draft must not
-- delete the clip (the clip cost provider minutes), and the column going back to NULL correctly
-- means "this clip has no draft", which makes the button available again. That is the right
-- behaviour: a reviewer who rejected and deleted a draft may well want a fresh one.

ALTER TABLE vizard_clips
  ADD COLUMN IF NOT EXISTS content_item_id BIGINT
  REFERENCES social_content_items(id) ON DELETE SET NULL;

-- Partial, so the many clips with no draft do not contend on a single NULL key. One draft per
-- clip; `social_content_items` may of course gather many clips over time, which is why the
-- uniqueness is on the clip and not on the item.
CREATE UNIQUE INDEX IF NOT EXISTS uq_vizard_clips_content_item
  ON vizard_clips (content_item_id) WHERE content_item_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_vizard_clips_draftable
  ON vizard_clips (org_id, status) WHERE content_item_id IS NULL;

COMMENT ON COLUMN vizard_clips.content_item_id IS
  'The reviewable draft this clip became, or NULL when it has none. Unique: one draft per clip, '
  'so a double-clicked button cannot produce two drafts that could be separately approved and '
  'published. NULL again after the draft is deleted, which re-enables the action.';
