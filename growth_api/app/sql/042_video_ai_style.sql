-- 042: a plan can choose the look of its videos' AI footage (looks.AI_STYLES; '' = auto).
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS video_ai_style TEXT NOT NULL DEFAULT '';
