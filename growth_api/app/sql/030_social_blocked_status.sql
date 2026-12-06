-- v30: tell a destination held back by a rule apart from one a platform rejected.
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup, so each statement is a no-op the second time.
--
-- THE DISTINCTION, AND WHY IT IS WORTH A STATUS.
--
-- `social.pre_publish_block` refuses a destination for reasons that are decisions rather than
-- faults: the destination has not been confirmed as somewhere this organisation may post, the
-- bot lacks permission in that channel, the community's minimum gap between promotional posts
-- has not elapsed, promotional clearance was never given. Every one of those used to land in
-- `failed`, beside "Telegram returned 400" and "the token expired".
--
-- That conflation has a cost an operator pays. `failed` invites a retry, and retrying any of the
-- reasons above produces the same refusal forever, because nothing about the platform is wrong.
-- What those need is a *person*: confirm the subreddit allows promotion, give the bot posting
-- rights, wait out the gap. `blocked` says so, and requirement 14's status vocabulary names it
-- for exactly this reason.
--
-- WHY A GUARDED CHECK REWRITE RATHER THAN DROP-AND-ADD EVERY BOOT.
--
-- Widening a CHECK means dropping and re-adding it, and ADD CONSTRAINT takes ACCESS EXCLUSIVE
-- and revalidates every row. Doing that unconditionally would re-lock and re-scan the table on
-- every container start for no change. The catalog test below makes the second run a true no-op,
-- which is what "idempotent" has to mean on a path that runs at boot.
--
-- `to_regclass` rather than a cast: a cast to regclass raises when the table is absent, and
-- while 015 does create it first (files run in filename order), a migration that cannot be read
-- out of order is a migration that breaks the first time someone reorders one.
DO $$
BEGIN
  IF to_regclass('social_platform_targets') IS NOT NULL AND NOT EXISTS (
       SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('social_platform_targets')
          AND conname  = 'social_platform_targets_status_check'
          AND pg_get_constraintdef(oid) LIKE '%blocked%') THEN
    ALTER TABLE social_platform_targets
      DROP CONSTRAINT IF EXISTS social_platform_targets_status_check;
    ALTER TABLE social_platform_targets
      ADD CONSTRAINT social_platform_targets_status_check
      CHECK (status IN ('processing', 'conversion_failed', 'draft',
                        'awaiting_review', 'changes_requested', 'approved',
                        'scheduled', 'publishing', 'published', 'failed',
                        'blocked', 'cancelled'));
  END IF;
END $$;

-- The same word has to be writable in the decision log, or recording the transition fails and
-- takes the publish attempt with it. `social_approvals` is append-only, so this widens what may
-- be written and rewrites nothing already there.
DO $$
BEGIN
  IF to_regclass('social_approvals') IS NOT NULL AND NOT EXISTS (
       SELECT 1 FROM pg_constraint
        WHERE conrelid = to_regclass('social_approvals')
          AND conname  = 'social_approvals_decision_check'
          AND pg_get_constraintdef(oid) LIKE '%blocked%') THEN
    ALTER TABLE social_approvals
      DROP CONSTRAINT IF EXISTS social_approvals_decision_check;
    ALTER TABLE social_approvals
      ADD CONSTRAINT social_approvals_decision_check
      CHECK (decision IN ('submitted', 'approved', 'rejected', 'changes_requested',
                          'scheduled', 'cancelled', 'published', 'failed', 'blocked',
                          'retried'));
  END IF;
END $$;

-- Blocked destinations are a worklist: they are the ones waiting on a human decision, and the
-- dashboard reads them per organisation.
CREATE INDEX IF NOT EXISTS idx_social_targets_blocked
  ON social_platform_targets (org_id, updated_at DESC)
  WHERE status = 'blocked';
