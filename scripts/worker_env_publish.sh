#!/usr/bin/env bash
# Hand the web host's configuration to the media worker. Runs as root ON THE LIGHTSAIL HOST.
#
# The worker needs the same secrets the web app has (POSTGRES_PASSWORD, SOCIAL_SECRET_KEY to
# decrypt settings saved in the UI, model keys), so its .env is derived from this host's .env
# rather than maintained by hand in a second place. Only the lines that differ are rewritten:
#
#   DB_HOST          this host's private address, reached over the VPC peering
#   WORKER_KINDS     all: the worker polls continuously, the web host every 15 minutes
#   MEDIA_BACKEND    s3, the storage both hosts share
#   MEDIA_S3_BUCKET  the media bucket
#   AWS_*            removed: the worker uses its EC2 instance role, never a static key
#
# The file is uploaded to the release bucket under config/worker.env with SSE. Root's AWS CLI on
# this host runs as the SSM hybrid role VyomQuantLightsailSSM, which may write that one key and
# nothing else; the worker's instance role may read that one key. The secrets never leave AWS.
set -euo pipefail

APP_DIR=${APP_DIR:-/srv/vq/app}
REL_BUCKET=${REL_BUCKET:-vyomquant-growth-947018-19b6un}
MEDIA_BUCKET=${MEDIA_BUCKET:-vyomquant-growth-media-947018}
REGION=${REGION:-ap-south-1}

cd "$APP_DIR"
[ -f .env ] || { echo "no .env in $APP_DIR" >&2; exit 1; }
PRIVATE_IP=${PRIVATE_IP:-$(hostname -I | awk '{print $1}')}

TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
chmod 600 "$TMP"
grep -vE '^(WORKER_KINDS|DB_HOST|MEDIA_BACKEND|MEDIA_S3_BUCKET|MEDIA_S3_PREFIX|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|AWS_REGION|PG_BIND_ADDR)=' .env > "$TMP"
cat >> "$TMP" <<EOF
DB_HOST=$PRIVATE_IP
WORKER_KINDS=all
MEDIA_BACKEND=s3
MEDIA_S3_BUCKET=$MEDIA_BUCKET
AWS_REGION=$REGION
EOF
aws s3 cp "$TMP" "s3://$REL_BUCKET/config/worker.env" --sse AES256 --only-show-errors --region "$REGION"
echo "published worker.env (DB_HOST=$PRIVATE_IP, bucket $MEDIA_BUCKET)"
