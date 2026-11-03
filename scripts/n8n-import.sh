#!/bin/bash
# Imports the definitions in n8n/workflows into the running n8n, skipping any whose name
# is already present, so it is safe to re-run after a rebuild.
#
# Everything is imported inactive. Activating a schedule trigger starts firing real jobs
# and some of them send email, so activation stays a separate deliberate step.
#
# The public API rejects a payload carrying id or active, so each file is reduced to the
# four fields it accepts.
set -euo pipefail
DIR=/srv/vq/app/n8n/workflows
API=http://127.0.0.1:5678/api/v1
ENVF=/srv/vq/app/.env
KEY=$(grep '^N8N_API_KEY=' "$ENVF" | sed -e 's/^[^=]*=//' -e 's/[[:space:]]*#.*//' | tr -d ' \r')
[ -n "$KEY" ] || { echo 'no N8N_API_KEY in .env'; exit 1; }

EXISTING=$(curl -sS -H "X-N8N-API-KEY: $KEY" "$API/workflows?limit=250" | jq -r '.data[].name')

CREATED=0; SKIPPED=0; FAILED=0
for F in "$DIR"/*.json; do
  NAME=$(jq -r '.name' "$F")
  if printf '%s\n' "$EXISTING" | grep -qxF "$NAME"; then
    echo "skip    $NAME"
    SKIPPED=$((SKIPPED+1))
    continue
  fi
  BODY=$(jq -c '{name, nodes, connections, settings}' "$F")
  OUT=$(curl -sS -w '\n%{http_code}' -X POST "$API/workflows" -H "X-N8N-API-KEY: $KEY" -H 'Content-Type: application/json' -d "$BODY")
  CODE=$(printf '%s' "$OUT" | tail -1)
  case "$CODE" in
    200|201) echo "created $NAME"; CREATED=$((CREATED+1)) ;;
    *) echo "FAILED  $NAME http=$CODE $(printf '%s' "$OUT" | head -n -1 | head -c 200)"; FAILED=$((FAILED+1)) ;;
  esac
done
echo "created=$CREATED skipped=$SKIPPED failed=$FAILED"
[ "$FAILED" -eq 0 ]
