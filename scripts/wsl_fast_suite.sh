#!/usr/bin/env bash
# Run the test suite inside WSL over the unix socket, against a database this script owns alone.
#
# THREE DIFFERENCES FROM wsl_run_tests.sh, all of which matter on this host.
#
# 1. The unix socket, not TCP loopback. `db.q` opens a connection per *statement*, so connect
#    latency multiplies by every query in the suite rather than amortising. Measured on this host
#    by an earlier session: 51 ms over TCP with scram, 32 ms with trust, 9.6 ms over the socket.
#    A full run over TCP takes about 45 minutes; over the socket it is a few minutes.
#
# 2. Its own database, `vqsocial`. `wsl_run_tests.sh` drops and recreates `vqtest`, and a
#    concurrent session doing the same mid-run produces failures in unrelated modules whose only
#    cause is the database vanishing underneath. That reads exactly like a code regression and is
#    not one -- an hour was lost to it here.
#
# 3. It does not pkill anything. An earlier version of this wrapper killed every pytest on the
#    host to guarantee a single writer, which also killed a different session's run against a
#    different database. Owning one database is the correct way to get isolation; killing other
#    people's processes is not.
#
# Takes the same arguments pytest does.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_fast_suite.sh -q --no-header
set -uo pipefail
PORT=5434
DB=vqsocial
ENV_DIR=/opt/vqtestenv
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[ -x "$ENV_DIR/bin/pytest" ] || { echo "run scripts/wsl_testenv.sh first"; exit 2; }

pg_ctlcluster 16 main start 2>/dev/null || true
for _ in $(seq 1 20); do
  pg_isready -p "$PORT" -q && break
  sleep 1
done
pg_isready -p "$PORT" -q || {
  echo "PostgreSQL did not come up on port $PORT; aborting rather than reporting test failures"
  tail -20 /var/log/postgresql/postgresql-16-main.log 2>/dev/null || true
  exit 2
}

su postgres -c "dropdb -p $PORT --if-exists $DB"
su postgres -c "createdb -p $PORT -O growth $DB"

cd "$REPO"
# Socket rather than host:port. The cluster trusts local connections, so no password is needed.
export GROWTH_DB_URL="host=/var/run/postgresql port=$PORT user=growth dbname=$DB"
# The suite sets these with os.environ.setdefault, so anything already exported would win and
# silently change what is under test.
unset ADMIN_USER ADMIN_PASSWORD GROWTH_API_KEY GROWTH_SECRET PRODUCT_WEBHOOK_SECRET SMTP_FROM
exec "$ENV_DIR/bin/python" -m pytest "$@"
