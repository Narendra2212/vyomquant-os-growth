-- v25: let a recording preset actually be applied, under confirmation.
--
-- Additive and idempotent: one value added to one CHECK vocabulary.
--
-- WHY THIS IS SAFE TO WIDEN HERE, UNLIKE 024.
--
-- `obs_commands.operation`'s CHECK is declared inline in `CREATE TABLE IF NOT EXISTS` in 019,
-- so it is created once with the table and never re-added. Replaying 019 is a no-op for it, and
-- a widening in a later file therefore persists. That is the opposite of
-- `media_assets_provider_check`, which 019 drops and re-adds explicitly because `media_assets`
-- predates it -- and which is why 'localclip' had to be declared in 019 itself. The difference
-- is whether the earlier file re-creates the constraint on every boot, and it is worth checking
-- per constraint rather than assuming.
--
-- WHAT THIS CHANGES ABOUT WHAT GROWTH OS MAY DO TO SOMEBODY'S COMPUTER.
--
-- Until now the vocabulary could express exactly two mutations of OBS state: start/stop a
-- recording, and switch to a scene an admin had named. Nothing could change a setting. 019's
-- own comment says so, and requirement 2.9 is the reason: a preset that silently rewrote an
-- operator's scene collection would be changing their OBS without asking.
--
-- `apply_template` changes the capture resolution and frame rate, which is a setting. It is an
-- exception to that rule and not a hole in it, because of four things that are enforced
-- elsewhere and recorded here so the constraint is not read as a blanket permission:
--
--   1. The argument is a preset *key*. The geometry is resolved from `RECORDING_TEMPLATES` on
--      the server, so no request shape exists that can set an arbitrary canvas size.
--   2. The route requires an explicit typed confirmation and `admin`, so it cannot happen as a
--      side effect of starting a recording.
--   3. The agent bounds the numbers independently and refuses while a recording is active.
--   4. The command's result carries the previous settings, so the change is reversible from the
--      command history rather than from memory.
--
-- Container and audio-device choices remain advisory and are deliberately *not* expressible:
-- they live in the operator's own output profile under machine-specific device names, and
-- guessing one wrong means silently recording no sound.

ALTER TABLE obs_commands DROP CONSTRAINT IF EXISTS obs_commands_operation_check;
ALTER TABLE obs_commands ADD CONSTRAINT obs_commands_operation_check
  CHECK (operation IN ('status', 'start', 'stop', 'pause', 'resume',
                       'list_scenes', 'switch_scene', 'connect', 'disconnect',
                       'apply_template'));

COMMENT ON COLUMN obs_commands.operation IS
  'Closed vocabulary of operations Growth OS may ask an agent to perform. The agent carries its '
  'own independent copy; two copies of one small list is the point, because the second holds '
  'when the first is wrong. `apply_template` is the only member that changes an OBS setting, '
  'and it is confirmation-gated, preset-only and reversible from its own result.';
