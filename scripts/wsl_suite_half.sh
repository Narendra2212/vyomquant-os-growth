#!/usr/bin/env bash
# Run one slice of the test suite, for a caller whose tool timeout cannot hold a whole run.
#
# WHY SLICES AND NOT A BACKGROUND RUN. `wsl_suite_bg.sh` detaches with `setsid`, which survives
# on some hosts and not on this one: the log came back zero bytes because the WSL instance was
# torn down when the launching `wsl.exe` returned. Several foreground runs each fit inside a 30
# minute timeout and leave their output where it can be read, which is worth more than one run
# that may or may not still be alive.
#
# Slices share the `vqsocial` database that wsl_fast_suite.sh owns, so they must run one after
# another and never at once. Running two concurrently produces failures in unrelated modules
# whose only cause is the database being recreated underneath -- which reads exactly like a code
# regression and is not one.
#
# The split is by file, in `ls` order, so it is stable between runs and every file lands in
# exactly one slice.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_suite_half.sh 1 4 /tmp/q1.log
#                                                                 ^ ^
#                                                                 | slices in total
#                                                                 this slice, 1-based
set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SLICE="${1:-1}"
SLICES="${2:-2}"
LOG="${3:-/tmp/slice-$SLICE-of-$SLICES.log}"
mapfile -t ALL < <(ls tests/test_*.py | sort)
COUNT=${#ALL[@]}
PER=$(( (COUNT + SLICES - 1) / SLICES ))
START=$(( (SLICE - 1) * PER ))
FILES=("${ALL[@]:$START:$PER}")
if [ "${#FILES[@]}" -eq 0 ]; then
  echo "slice $SLICE of $SLICES is empty ($COUNT files)" | tee "$LOG"
  exit 0
fi
echo "slice $SLICE of $SLICES: ${#FILES[@]} of $COUNT files, starting at ${FILES[0]}" > "$LOG"
bash scripts/wsl_fast_suite.sh "${FILES[@]}" -q -rf --tb=line --no-header >> "$LOG" 2>&1
tail -30 "$LOG"
