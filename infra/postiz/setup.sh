#!/bin/bash
# First install or re-apply on the Postiz host. Idempotent: secrets are generated once and kept.
set -euo pipefail
cd "$(dirname "$0")"
DOMAIN=${1:-postiz.vyomquant.in}
umask 077
if [ ! -f .env ]; then
  rnd() { openssl rand -hex 24; }
  DBPW=$(rnd); TPW=$(rnd)
  cat > .env <<ENV
POSTIZ_DOMAIN=$DOMAIN
POSTIZ_DB_PASSWORD=$DBPW
TEMPORAL_DB_PASSWORD=$TPW
MAIN_URL=https://$DOMAIN
FRONTEND_URL=https://$DOMAIN
NEXT_PUBLIC_BACKEND_URL=https://$DOMAIN/api
BACKEND_INTERNAL_URL=http://localhost:3000
JWT_SECRET=$(openssl rand -hex 48)
DATABASE_URL=postgresql://postiz:$DBPW@postiz-postgres:5432/postiz
REDIS_URL=redis://postiz-redis:6379
TEMPORAL_ADDRESS=temporal:7233
IS_GENERAL=true
DISABLE_REGISTRATION=false
RUN_CRON=true
STORAGE_PROVIDER=local
UPLOAD_DIRECTORY=/uploads
NEXT_PUBLIC_UPLOAD_DIRECTORY=/uploads
API_LIMIT=30
MASTODON_URL=https://mastodon.social
NX_ADD_PLUGINS=false
ENV
fi
[ -f keys.env ] || touch keys.env
./load-keys.sh || echo "no platform keys loaded yet"
docker compose pull -q
docker compose up -d
docker compose ps --format '{{.Name}} {{.Status}}'
