#!/usr/bin/env bash
# One-time setup: creates .env with strong random secrets, then starts everything.
set -euo pipefail
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  cp .env.example .env
  for k in POSTGRES_PASSWORD GROWTH_API_KEY GROWTH_SECRET ADMIN_PASSWORD PRODUCT_WEBHOOK_SECRET; do
    v=$(openssl rand -hex 24)
    sed -i "s|^$k=.*|$k=$v|" .env
  done
  echo "Created .env with random secrets."
  echo "Now fill in: ANTHROPIC_API_KEY, SMTP_*, YOUTUBE_API_KEY, TELEGRAM_*, domains, company name/city."
  echo "Then run ./setup.sh again."
  exit 0
fi
missing=$(grep -E '^(ANTHROPIC_API_KEY|SMTP_HOST|SMTP_USER|SMTP_PASSWORD|SMTP_FROM|GROWTH_DOMAIN|N8N_DOMAIN)=$' .env || true)
if [ -n "$missing" ]; then echo "Still empty in .env:"; echo "$missing"; exit 1; fi
docker compose up -d --build
echo "Waiting for growth-api..."
for i in $(seq 1 30); do docker compose exec -T growth-api python -c "import urllib.request;urllib.request.urlopen('http://localhost:8080/health')" 2>/dev/null && break; sleep 2; done
KEY=$(grep ^GROWTH_API_KEY= .env | cut -d= -f2)
docker compose exec -T growth-api python -c "
import urllib.request as u
for p in ('/launch/seed',):
    r=u.Request('http://localhost:8080'+p,method='POST',headers={'x-api-key':'$KEY'}); print(p, u.urlopen(r).read().decode())"
GD=$(grep ^GROWTH_DOMAIN= .env | cut -d= -f2); ND=$(grep ^N8N_DOMAIN= .env | cut -d= -f2)
cat <<MSG

Done. Next:
  1. Open https://$ND , create the n8n owner account, import n8n/workflows/*.json (see README).
  2. Generate the launch copy kit (uses Claude, ~1 min):
       curl -X POST -H "x-api-key: $KEY" https://$GD/launch/kit
  3. Admin login: https://$GD/approvals  (user: $(grep ^ADMIN_USER= .env | cut -d= -f2), password in .env)
MSG
