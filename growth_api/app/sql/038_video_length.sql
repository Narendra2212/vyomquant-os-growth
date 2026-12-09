-- 038: the video length a one-off pipeline request asked for ('short' | 'standard' | 'long';
-- empty = read it from the topic, else long).
ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS video_length TEXT NOT NULL DEFAULT '';
