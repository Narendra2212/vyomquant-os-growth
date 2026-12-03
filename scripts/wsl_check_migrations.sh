#!/usr/bin/env bash
# Apply every migration twice against a throwaway database and run the schema probes.
#
# Wraps scripts/check_migrations.py with the cluster start and database creation, for the same
# reason wsl_suite.sh wraps the test run: the distro is started on demand here, so a cluster
# started in a previous `wsl` call is already gone.
#
# A separate database from the test suite's `vqtest`, so this can be run while the suite is not,
# and so a failure here never leaves the suite's database half-migrated.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_check_migrations.sh
set -uo pipefail
PORT=5434
DB=vqmigcheck
ENV_DIR=/opt/vqtestenv
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

pg_ctlcluster 16 main start 2>/dev/null || true
for _ in $(seq 1 20); do
  pg_isready -p "$PORT" -q && break
  sleep 1
done
pg_isready -p "$PORT" -q || { echo "PostgreSQL did not come up on port $PORT"; exit 2; }

su postgres -c "dropdb -p $PORT --if-exists $DB"
su postgres -c "createdb -p $PORT -O growth $DB"

cd "$REPO"
export GROWTH_DB_URL="postgresql://growth:growth@127.0.0.1:$PORT/$DB"
exec "$ENV_DIR/bin/python" scripts/check_migrations.py
