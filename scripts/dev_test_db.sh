#!/usr/bin/env bash
# Developer helper: start a local PostgreSQL for the test suite and ensure the
# role and database the suite expects exist.
#
# The suite needs a live PostgreSQL (tests/test_growth.py calls migrate.run()).
# On this Windows host Docker is absent and the native PostgreSQL 16 bin/ is
# empty, so the WSL cluster is the only working option. Run from the repo root:
#
#   wsl -d Ubuntu-24.04 -u root -- bash /mnt/c/.../scripts/dev_test_db.sh
#
# then point the suite at the DSN this script prints.
#
# Two things about the DSN, both learned the hard way:
#
#   1. Use the address this script prints, not 127.0.0.1. The WSL2 localhost
#      relay works intermittently and fails as "server closed the connection
#      unexpectedly" or a connection timeout, with the cluster perfectly healthy
#      inside WSL. The VM's own address always works. It changes when WSL
#      restarts, which is why the script prints it rather than documenting one.
#
#   2. WSL shuts the VM down when nothing is running in it, which kills the
#      cluster mid-run. Hold it open in another terminal for the duration:
#
#        wsl -d Ubuntu-24.04 -u root -- bash -c "while true; do sleep 60; done"
set -euo pipefail

DB_NAME="${DB_NAME:-vqtest}"
DB_USER="${DB_USER:-growth}"
DB_PASS="${DB_PASS:-growth}"

pg_ctlcluster 16 main start 2>/dev/null || true
for _ in $(seq 1 20); do
  pg_isready -q && break
  sleep 1
done
pg_isready || { echo "postgres did not come up" >&2; exit 1; }

run_sql() { su - postgres -c "psql -v ON_ERROR_STOP=1 -tAc \"$1\""; }

if [ "$(run_sql "SELECT count(*) FROM pg_roles WHERE rolname='${DB_USER}'")" = "0" ]; then
  run_sql "CREATE ROLE ${DB_USER} LOGIN SUPERUSER PASSWORD '${DB_PASS}'"
fi
if [ "$(run_sql "SELECT count(*) FROM pg_database WHERE datname='${DB_NAME}'")" = "0" ]; then
  run_sql "CREATE DATABASE ${DB_NAME} OWNER ${DB_USER}"
fi

# Accept password logins over TCP from the Windows side.
CONF_DIR=/etc/postgresql/16/main
grep -q "listen_addresses = '\*'" "${CONF_DIR}/postgresql.conf" \
  || echo "listen_addresses = '*'" >> "${CONF_DIR}/postgresql.conf"
grep -q "0.0.0.0/0" "${CONF_DIR}/pg_hba.conf" \
  || echo "host all all 0.0.0.0/0 md5" >> "${CONF_DIR}/pg_hba.conf"
pg_ctlcluster 16 main reload 2>/dev/null || true

PORT="$(pg_lsclusters -h | awk '$1=="16" && $2=="main" {print $3}')"
ADDR="$(hostname -I | awk '{print $1}')"
echo "ready: postgresql://${DB_USER}:${DB_PASS}@${ADDR}:${PORT:-5432}/${DB_NAME}"
echo
echo "PowerShell:"
echo "  \$env:GROWTH_DB_URL='postgresql://${DB_USER}:${DB_PASS}@${ADDR}:${PORT:-5432}/${DB_NAME}'"
