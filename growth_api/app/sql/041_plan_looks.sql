-- 041: a content plan can choose how its carousels look and how its videos look and sound.
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS carousel_theme TEXT NOT NULL DEFAULT '';
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS video_voice TEXT NOT NULL DEFAULT '';
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS video_theme TEXT NOT NULL DEFAULT '';
