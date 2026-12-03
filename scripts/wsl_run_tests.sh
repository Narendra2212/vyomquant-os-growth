#!/usr/bin/env bash
# Run the test suite inside WSL against the local PostgreSQL cluster.
#
# Takes the same arguments pytest does; with none, it runs everything. The database is recreated
# first, because the suite's fixtures assume they are the only writer and an interrupted earlier
# run leaves rows that make later modules fail in ways that have nothing to do with the code --
# the steering file records this as a real trap.
#
# ONE DATABASE PER RUNNER, because the drop is destructive to anyone else using it.
#
# `VQ_TEST_DB` names the database, defaulting to `vqtest`. It exists because two agents working
# on this tree at once each invoked this script, and the `dropdb` below then pulled the database
# out from under the other one mid-run: the symptom is a wall of
# "FATAL: the database system is shutting down" and "terminating connection due to administrator
# command" errors that look like code failures and are not. Set it to something unique when more
# than one person or process might be running the suite:
#
#   VQ_TEST_DB=vqtest_alice wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_run_tests.sh
#
# The default is unchanged so an existing invocation behaves exactly as before.
#
# Usage, from the repository root:
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_run_tests.sh
#   wsl -d Ubuntu-24.04 -u root -- bash scripts/wsl_run_tests.sh tests/test_vizard.py -q
set -uo pipefail

ENV_DIR=/opt/vqtestenv
PORT=5434
DB="${VQ_TEST_DB:-vqtest}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

[ -x "$ENV_DIR/bin/pytest" ] || { echo "run scripts/wsl_testenv.sh first"; exit 2; }

# `su postgres` rather than sudo: this script is run as root and the cluster's superuser is
# postgres. --if-exists so a first run on a clean host does not fail on the drop.
su postgres -c "dropdb -p $PORT --if-exists $DB"
su postgres -c "createdb -p $PORT -O growth $DB"

cd "$REPO"
# 127.0.0.1 inside WSL, so nothing crosses the Windows boundary. The `growth` role is trusted
# for local connections by the cluster's pg_hba, which is why no password is needed here.
export GROWTH_DB_URL="postgresql://growth:growth@127.0.0.1:$PORT/$DB"

# The suite sets these with os.environ.setdefault, so anything already exported would win and
# silently change what is under test. Unset them so the suite's own values apply -- a real
# ADMIN_USER leaking in from a shell is what makes test_growth.py fail with 401s.
unset ADMIN_USER ADMIN_PASSWORD GROWTH_API_KEY GROWTH_SECRET PRODUCT_WEBHOOK_SECRET SMTP_FROM

exec "$ENV_DIR/bin/python" -m pytest "$@"
