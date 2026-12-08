-- 037: a video can wait for a person to approve its AI-written script before any voiceover,
-- footage or render work is spent on it (status 'awaiting_script'), and a one-off pipeline
-- request can ask for that pause (autopilot_plans.approve_script).
DO $$
BEGIN
  IF NOT EXISTS (
      SELECT 1 FROM pg_constraint
       WHERE conrelid = 'video_projects'::regclass AND contype = 'c'
         AND pg_get_constraintdef(oid) LIKE '%awaiting_script%') THEN
    ALTER TABLE video_projects DROP CONSTRAINT IF EXISTS video_projects_status_check;
    ALTER TABLE video_projects ADD CONSTRAINT video_projects_status_check
      CHECK (status IN ('queued', 'running', 'blocked', 'awaiting_script', 'awaiting_review',
                        'ready', 'failed', 'cancelled'));
  END IF;
END $$;

ALTER TABLE autopilot_plans ADD COLUMN IF NOT EXISTS approve_script BOOLEAN NOT NULL DEFAULT false;
