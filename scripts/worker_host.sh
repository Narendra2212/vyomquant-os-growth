#!/usr/bin/env bash
# Install or update the media worker. Runs as root ON THE WORKER HOST (EC2 vyomquant-growth,
# i-0e56f710bca007605, in the default VPC peered with the Lightsail database host).
#
#   1. stops the legacy web stack this instance used to run (/opt/vq/app), which would otherwise
#      come back on every boot with its own stale database
#   2. checks out origin/main into /opt/vq/worker (the repository is public; no key needed)
#   3. fetches the .env published by scripts/worker_env_publish.sh on the web host
#   4. builds and starts docker-compose.worker.yml, then shows the worker's capability report
#
# Idempotent: run it again to pick up a new commit. It is what the deploy workflow runs after
# the web host is healthy.
set -euo pipefail

REPO=${REPO:-https://github.com/Narendra2212/vyomquant-os-growth.git}
DIR=${DIR:-/opt/vq/worker}
REL_BUCKET=${REL_BUCKET:-vyomquant-growth-947018-19b6un}
REGION=${REGION:-ap-south-1}
BRANCH=${BRANCH:-main}

say() { echo "$(date -u +%FT%TZ) $*"; }

if [ -f /opt/vq/app/docker-compose.yml ] && docker compose -f /opt/vq/app/docker-compose.yml ps -q 2>/dev/null | grep -q .; then
  say "stopping the legacy web stack in /opt/vq/app (volumes kept)"
  docker compose -f /opt/vq/app/docker-compose.yml down
fi

if [ -d "$DIR/.git" ]; then
  git -C "$DIR" fetch --quiet origin "$BRANCH"
  git -C "$DIR" checkout --quiet -B "$BRANCH" "origin/$BRANCH"
else
  mkdir -p "$(dirname "$DIR")"
  git clone --quiet --branch "$BRANCH" "$REPO" "$DIR"
fi
say "worker code at $(git -C "$DIR" log -1 --oneline)"

umask 077
aws s3 cp "s3://$REL_BUCKET/config/worker.env" "$DIR/.env" --only-show-errors --region "$REGION"
grep -q '^DB_HOST=' "$DIR/.env" || { echo "worker.env has no DB_HOST; run scripts/worker_env_publish.sh on the web host" >&2; exit 1; }

cd "$DIR"
docker compose -f docker-compose.worker.yml up -d --build --remove-orphans
sleep 15
docker compose -f docker-compose.worker.yml ps
say "worker log:"
docker compose -f docker-compose.worker.yml logs --tail 25 media-worker
