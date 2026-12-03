#!/usr/bin/env bash
# Start the PostgreSQL cluster, then run the test suite. One invocation, so the cluster is
# guaranteed up for the run.
#
# WHY THIS EXISTS. `wsl_run_tests.sh` assumes a running cluster. On this host the distro is
# started on demand and stopped when the last session exits, so a `pg_ctlcluster start` issued
# in one `wsl` call is gone by the next one -- the whole suite then fails at `dropdb` with
# "connection refused", which reads like a broken harness rather than a stopped service.
#
# Takes the same arguments pytest does.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_suite.sh -q --no-header
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_suite.sh tests/test_social.py -q
set -uo pipefail
PORT=5434
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Idempotent: already-running is success, not an error.
pg_ctlcluster 16 main start 2>/dev/null || true
for _ in $(seq 1 20); do
  pg_isready -p "$PORT" -q && break
  sleep 1
done
if ! pg_isready -p "$PORT" -q; then
  echo "PostgreSQL did not come up on port $PORT; aborting rather than reporting test failures"
  pg_lsclusters || true
  tail -20 /var/log/postgresql/postgresql-16-main.log 2>/dev/null || true
  exit 2
fi
echo "postgres ready on $PORT"

exec bash "$REPO/scripts/wsl_run_tests.sh" "$@"
