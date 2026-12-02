#!/usr/bin/env bash
# Start a full suite run inside WSL in the background, logging where Windows can read it.
#
# Backgrounded because a complete run outruns the tool timeouts a caller is likely to have, and
# a run killed part-way leaves the database in a state that makes the *next* run fail for
# unrelated reasons. The log goes into the repository rather than /tmp so it can be tailed from
# either side of the WSL boundary. Poll it with:
#   wsl -d Ubuntu-24.04 -u root -- tail -5 wsl_full.log
set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
pkill -f 'pytest' >/dev/null 2>&1 || true
: > wsl_full.log
nohup bash scripts/wsl_run_tests.sh -q -rf --tb=line --no-header >> wsl_full.log 2>&1 &
echo "started pid $!"
