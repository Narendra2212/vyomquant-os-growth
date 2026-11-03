#!/bin/bash
# Copies the dumps for today and an encrypted copy of .env to S3.
#
# .env is encrypted before upload because it carries every credential, including
# N8N_ENCRYPTION_KEY, which is the only thing that can decrypt the credentials held
# inside the n8n dump. Encryption here guards against the bucket being read, not
# against this host being compromised: anyone on the host can already read .env.
#
# The passphrase lives in /srv/vq/.backup-pass. Keep a copy off this host, or losing
# the host leaves every .env backup unreadable.
set -euo pipefail
BUCKET=s3://vq-growth-backups-273709947018
DIR=/srv/vq/app/backups
DAY=$(date +%F)
AWS=/usr/local/bin/aws
PASS=/srv/vq/.backup-pass
ENVF=/srv/vq/app/.env
TS() { date -u +%FT%TZ; }

N=0
for F in "$DIR"/globals-$DAY.sql.gz "$DIR"/growth-$DAY.sql.gz "$DIR"/listmonk-$DAY.sql.gz "$DIR"/n8n-$DAY.sql.gz; do
  [ -f "$F" ] || continue
  $AWS s3 cp "$F" "$BUCKET/postgres/" --only-show-errors
  echo "$(TS) uploaded $(basename "$F") ($(stat -c%s "$F") bytes)"
  N=$((N+1))
done
[ "$N" -gt 0 ] || echo "$(TS) WARNING no dumps found for $DAY"

if [ -r "$PASS" ] && [ -r "$ENVF" ]; then
  T=$(mktemp)
  openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -in "$ENVF" -out "$T" -pass file:"$PASS"
  $AWS s3 cp "$T" "$BUCKET/env/env-$DAY.enc" --only-show-errors
  echo "$(TS) uploaded env-$DAY.enc ($(stat -c%s "$T") bytes, aes-256-cbc)"
  rm -f "$T"
else
  echo "$(TS) WARNING .env not backed up, cannot read $PASS or $ENVF"
fi
