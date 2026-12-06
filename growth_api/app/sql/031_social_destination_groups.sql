-- v31: a named set of destinations, so a recurring campaign is one choice rather than nine.
--
-- Additive and idempotent, as every file here must be: migrate.run() executes all of them on
-- every startup, so each statement is a no-op the second time.
--
-- WHAT THIS IS FOR, AND WHAT IT IS NOT.
--
-- Requirement 3 asks for Account Groups. The problem it solves is mechanical: an operator who
-- publishes the same kind of campaign every week ticks the same eight destinations every week,
-- and the eighth is the one they eventually forget. A group names that set once.
--
-- It is NOT a permission, a schedule or an approval. Selecting a group expands to exactly the
-- destinations it contains and then every per-destination gate runs as it always did --
-- confirmation, permissions, frequency, promotional clearance. A group that contained an
-- unconfirmed subreddit does not make it postable; it makes it *selected*, and the gate still
-- blocks it. Nothing here is a second route past the approval queue.
--
-- WHY IT IS NOT social_accounts.identity_key.
--
-- Those overlap and are different things. `identity_key` is which of the three marketing
-- identities owns an account -- a fact about the account, one value, set when it is connected.
-- A group is an operator's working set, many-to-many, renamed and re-membered freely, and spans
-- identities on purpose: a launch announcement goes out from all three. Collapsing one into the
-- other would mean either an account in several identities or a group of exactly one identity,
-- and neither is what anybody asked for.
CREATE TABLE IF NOT EXISTS social_destination_groups (
  id          BIGSERIAL PRIMARY KEY,
  org_id      BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  name        TEXT NOT NULL,
  -- What the set is for, in the operator's words. Shown beside the name at selection time,
  -- because "Launch set" means nothing to the person who did not create it.
  description TEXT NOT NULL DEFAULT '',
  created_by  BIGINT REFERENCES users(id),
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  CONSTRAINT social_destination_groups_name_len CHECK (char_length(name) BETWEEN 1 AND 80)
);

-- Case-folded, so "Launch set" and "launch set" cannot both exist. Two groups whose names
-- differ only in case is a mistake every time, and the operator who made it will not see which
-- one they selected.
CREATE UNIQUE INDEX IF NOT EXISTS uq_social_groups_name
  ON social_destination_groups (org_id, lower(name));

CREATE TABLE IF NOT EXISTS social_destination_group_members (
  group_id       BIGINT NOT NULL REFERENCES social_destination_groups(id) ON DELETE CASCADE,
  -- CASCADE, because a group holding a destination that no longer exists would silently publish
  -- to fewer places than its name promises. Losing a member is visible on the groups page;
  -- a dangling reference is not.
  destination_id BIGINT NOT NULL REFERENCES social_destinations(id) ON DELETE CASCADE,
  org_id         BIGINT NOT NULL DEFAULT 1 REFERENCES organisations(id),
  added_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (group_id, destination_id)
);

CREATE INDEX IF NOT EXISTS idx_social_group_members_dest
  ON social_destination_group_members (destination_id);
CREATE INDEX IF NOT EXISTS idx_social_groups_org
  ON social_destination_groups (org_id, name);
