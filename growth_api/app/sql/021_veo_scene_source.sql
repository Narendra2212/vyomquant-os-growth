-- v21: record whether a Veo scene's clip was generated or supplied by an operator.
--
-- Additive and idempotent, as every file here must be: migrate.py executes all of them on every
-- startup, so each statement is a no-op the second time.
--
-- WHY THIS IS A COLUMN AND NOT A SENTENCE IN last_error.
--
-- `veo_scenes.media_asset_id` can arrive two ways. The worker stores a generated MP4 and points
-- the scene at it, or an operator substitutes a clip that is already in the media library --
-- which is the *only* way the storyboard's `product_demo` beat is ever filled, because a model
-- asked for a VyomQuant screen invents one and an invented screen in an advertisement
-- misrepresents the product.
--
-- The first implementation wrote "supplied from the media library, not generated" into
-- `last_error` on an otherwise-healthy `ready` row. That is wrong twice. It puts a non-error in
-- the error column, where the scenes table renders it as though something had gone wrong. And
-- it makes the distinction unqueryable: `/admin/veo` has a card headed "Generated media library",
-- and a real screen recording listed there with nothing marking it as real is the exact
-- misrepresentation the rest of this feature is built to prevent -- in the opposite direction.
--
-- A reviewer approving a cut has to be able to tell which footage is synthetic. That is a fact
-- about the row, so it is a column on the row.
--
-- 'generated' is the default and backfills every existing row, which is correct: before this
-- migration the only way a scene reached `ready` was through `_store_scene`.
ALTER TABLE veo_scenes
  ADD COLUMN IF NOT EXISTS clip_source TEXT NOT NULL DEFAULT 'generated';

-- Constrained, and added separately so the file stays idempotent -- ADD CONSTRAINT has no
-- IF NOT EXISTS, so it is guarded by a catalogue lookup rather than by an error nobody sees.
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'veo_scenes_clip_source_check') THEN
    ALTER TABLE veo_scenes
      ADD CONSTRAINT veo_scenes_clip_source_check
      CHECK (clip_source IN ('generated', 'operator_supplied'));
  END IF;
END $$;

-- The compliance question -- "which clips in this campaign are synthetic" -- read per pack.
CREATE INDEX IF NOT EXISTS idx_veo_scenes_clip_source
  ON veo_scenes (scene_pack_id, clip_source);
