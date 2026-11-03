#!/bin/bash
# Dumps every database in the cluster plus role definitions, one gzipped file each.
#
# The growth database alone is not enough: listmonk holds subscribers and n8n holds
# workflows plus encrypted credentials. Roles are dumped separately because restoring
# onto a fresh cluster must recreate the listmonk and n8n logins before their dumps
# will load.
#
# pipefail matters here: without it a failing pg_dump still leaves a valid small gzip,
# so a broken backup would look like a good one.
#
# Runs inside the postgres:16 backup container, which already has PGPASSWORD set.
# Usage: pg-backup.sh [output-dir]
set -euo pipefail
OUT="${1:-/backups}"
DAY=$(date +%F)
HOST=postgres
DBUSER=growth
mkdir -p "$OUT"

# Roles and cluster-wide settings. No table data, so this stays tiny.
pg_dumpall -h "$HOST" -U "$DBUSER" --globals-only | gzip > "$OUT/globals-$DAY.sql.gz.part"
mv "$OUT/globals-$DAY.sql.gz.part" "$OUT/globals-$DAY.sql.gz"

# Write to .part first so the uploader never picks up a half-written dump.
for DB in growth listmonk n8n; do
  if psql -h "$HOST" -U "$DBUSER" -d postgres -tAc "select 1 from pg_database where datname='$DB'" | grep -q 1; then
    pg_dump -h "$HOST" -U "$DBUSER" "$DB" | gzip > "$OUT/$DB-$DAY.sql.gz.part"
    mv "$OUT/$DB-$DAY.sql.gz.part" "$OUT/$DB-$DAY.sql.gz"
    echo "$(date -u +%FT%TZ) dumped $DB $(stat -c%s "$OUT/$DB-$DAY.sql.gz") bytes"
  else
    echo "$(date -u +%FT%TZ) skipped $DB, no such database"
  fi
done

find "$OUT" -name '*.sql.gz' -mtime +14 -delete
find "$OUT" -name '*.part' -mtime +1 -delete
