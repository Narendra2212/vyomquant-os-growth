#!/usr/bin/env bash
# Start a full suite run inside WSL in the background, with the cluster brought up first.
#
# The combination of scripts/wsl_full_bg.sh (nohup, so the run survives the caller going away)
# and scripts/wsl_suite.sh (starts the cluster in the same invocation as the run).
#
# WHY BOTH HALVES ARE NEEDED. A complete run takes about 45 minutes, which outruns the tool
# timeouts an agent is likely to have, and a run killed part-way leaves the database in a state
# that makes the *next* run fail for unrelated reasons. Meanwhile the distro is started on demand
# on this host, so a cluster started in an earlier `wsl` call is already gone by the time the run
# begins.
#
# Poll it from either side of the boundary:
#   wsl -d Ubuntu-24.04 -u root -- tail -5 wsl_suite.log
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_suite_bg.sh
set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# One run at a time. Two suites sharing one database produce duplicate-key errors in unrelated
# modules, which reads as broken code rather than as two writers -- an hour was lost to exactly
# that before this line existed.
pkill -f 'pytest' >/dev/null 2>&1 || true
sleep 1
: > wsl_suite.log
nohup bash scripts/wsl_suite.sh -q -rf --tb=line --no-header >> wsl_suite.log 2>&1 &
echo "started pid $!"
