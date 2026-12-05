#!/usr/bin/env bash
# Start a full suite run inside WSL in the background, over the socket, and survive the caller.
#
# WHY THIS EXISTS. A complete run takes several minutes to tens of minutes, which outruns the
# tool timeouts an agent is likely to have, and a run killed part-way leaves the database in a
# state that makes the *next* run fail for unrelated reasons.
#
# `setsid` rather than a bare `nohup ... &`: on this host the WSL session ends as soon as the
# launching `wsl.exe` returns, and a backgrounded child in that session goes with it. Detaching
# into a new session group is what makes the run outlive the invocation that started it.
#
# It does NOT pkill other pytest processes. An earlier version did, to guarantee a single writer,
# and killed a different agent session's run against a different database. Owning one database
# (scripts/wsl_fast_suite.sh uses `vqsocial`) is the correct way to get isolation.
#
# Poll it from either side of the boundary:
#   wsl -d Ubuntu-24.04 -u root -- tail -5 wsl_suite.log
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_suite_bg.sh [pytest args]
set -uo pipefail
cd "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG=wsl_suite.log
: > "$LOG"
if [ "$#" -eq 0 ]; then
  set -- -q -rf --tb=line --no-header
fi
setsid nohup bash scripts/wsl_fast_suite.sh "$@" >> "$LOG" 2>&1 < /dev/null &
echo "started pid $! -> $LOG"
