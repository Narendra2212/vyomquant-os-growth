#!/usr/bin/env bash
# Runs ON the instance (first boot via user-data, later via SSM Run Command from scripts/aws_deploy.sh).
# Usage: remote_deploy.sh <region> <ssm_path> <bucket> <release_key> [--import-workflows]
set -euo pipefail
REGION="$1"; SSM_PATH="$2"; BUCKET="$3"; KEY="$4"; IMPORT="${5:-}"
APP=/opt/vq/app
export AWS_DEFAULT_REGION="$REGION"
mkdir -p /opt/vq/releases "$APP"
exec 9>/opt/vq/deploy.lock
flock -w 1800 9 || { echo "another deploy is still running"; exit 1; }

echo "==> fetching $KEY"
aws s3 cp "s3://$BUCKET/$KEY" /opt/vq/releases/app.zip --only-show-errors
rm -rf /opt/vq/releases/current && mkdir -p /opt/vq/releases/current
unzip -q /opt/vq/releases/app.zip -d /opt/vq/releases/current
SRC=$(find /opt/vq/releases/current -maxdepth 2 -name docker-compose.yml -printf '%h\n' | head -1)
rsync -a --delete --exclude backups --exclude .env "$SRC/" "$APP/"

echo "==> building .env from SSM $SSM_PATH"
cp "$APP/.env.example" "$APP/.env.new"
aws ssm get-parameters-by-path --path "$SSM_PATH" --with-decryption --recursive \
  --query 'Parameters[*].[Name,Value]' --output text |
while IFS=$'\t' read -r name value; do
  k="${name##*/}"
  [ "$k" = "BACKUP_BUCKET" ] && continue
  if grep -q "^$k=" "$APP/.env.new"; then
    python3 - "$APP/.env.new" "$k" "$value" <<'PY'
import sys, re
path, k, v = sys.argv[1:]
s = open(path).read()
s = re.sub(rf"^{re.escape(k)}=.*$", lambda m: f"{k}={v}", s, flags=re.M)
open(path, "w").write(s)
PY
  else
    printf '%s=%s\n' "$k" "$value" >> "$APP/.env.new"
  fi
done
chmod 600 "$APP/.env.new" && mv "$APP/.env.new" "$APP/.env"

for req in ANTHROPIC_API_KEY SMTP_USER SMTP_PASSWORD; do
  grep -qE "^$req=.+" "$APP/.env" || echo "WARNING: $req not set in SSM yet (run scripts/aws_set_secrets.sh). Related features will fail until it is."
done

echo "==> starting containers"
cd "$APP"
docker compose up -d --build --remove-orphans

echo "==> waiting for growth-api"
for i in $(seq 1 60); do
  docker compose exec -T growth-api python -c "import urllib.request;urllib.request.urlopen('http://localhost:8080/health')" 2>/dev/null && break
  sleep 3
done
API_KEY=$(grep ^GROWTH_API_KEY= .env | cut -d= -f2)
docker compose exec -T growth-api python -c "
import urllib.request as u
r=u.Request('http://localhost:8080/launch/seed',method='POST',headers={'x-api-key':'$API_KEY'})
print('seed:', u.urlopen(r).read().decode())"

if [ "$IMPORT" = "--import-workflows" ] || [ ! -f /opt/vq/.workflows_imported ]; then
  echo "==> importing n8n workflows (they arrive INACTIVE; activate them in the n8n UI)"
  for i in $(seq 1 40); do docker compose exec -T n8n wget -qO- http://localhost:5678/healthz >/dev/null 2>&1 && break; sleep 3; done
  if docker compose exec -T n8n n8n import:workflow --separate --input=/workflows; then
    touch /opt/vq/.workflows_imported
  else
    echo "WARNING: CLI import failed; import n8n/workflows/*.json from the n8n UI instead."
  fi
fi

echo "==> installing backup sync"
cat > /etc/cron.d/vq-backup-sync <<CRON
30 3 * * * root /snap/bin/aws s3 sync $APP/backups s3://$BUCKET/backups/ --only-show-errors --region $REGION
CRON
docker image prune -f >/dev/null
docker compose ps
echo "DEPLOY OK"
