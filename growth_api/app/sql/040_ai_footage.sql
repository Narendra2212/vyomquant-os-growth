-- 040: self-hosted AI footage scenes (Wan 2.2 on the on-demand GPU), replacing paid Veo.
DO $$
BEGIN
  IF NOT EXISTS (
      SELECT 1 FROM pg_constraint
       WHERE conrelid = 'video_scenes'::regclass AND contype = 'c'
         AND pg_get_constraintdef(oid) LIKE '%generated%') THEN
    ALTER TABLE video_scenes DROP CONSTRAINT IF EXISTS video_scenes_visual_check;
    ALTER TABLE video_scenes ADD CONSTRAINT video_scenes_visual_check
      CHECK (visual IN ('motion', 'screen', 'stock', 'generated'));
  END IF;
END $$;
