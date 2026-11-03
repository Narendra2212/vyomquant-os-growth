#!/bin/bash
# Calls one Growth OS API endpoint and logs the outcome.
#
# n8n is the intended scheduler: main.py opens with "n8n schedules and triggers; this
# service holds the logic". Until n8n is deployed these cron entries drive the jobs that
# need no request body. Jobs needing a data source (creator discovery, reply
# classification) or OAuth (social publishing) still require n8n.
#
# Usage: growth_cron.sh /outreach/draft-due
set -u
ENV_FILE=/srv/vq/app/.env
LOG=/home/ubuntu/growth-cron.log
EP="${1:?usage: growth_cron.sh /endpoint}"
read_env() { grep "^$1=" "$ENV_FILE" | sed -e "s/^[^=]*=//" -e "s/[[:space:]]*#.*//" | tr -d " \\r"; }
BASE=$(read_env GROWTH_PUBLIC_URL)
KEY=$(read_env GROWTH_API_KEY)
TS=$(date -u +%FT%TZ)
if [ -z "$BASE" ] || [ -z "$KEY" ]; then
  echo "$TS $EP SKIPPED missing url or key" >> "$LOG"
  exit 1
fi
OUT=$(curl -sS -m 120 -w "\\n%{http_code}" -X POST -H "x-api-key: $KEY" "$BASE$EP" 2>&1)
CODE=$(printf "%s" "$OUT" | tail -1)
PAYLOAD=$(printf "%s" "$OUT" | head -n -1 | tr -d "\\n" | head -c 300)
echo "$TS $EP $CODE $PAYLOAD" >> "$LOG"
if [ "$(wc -l < "$LOG")" -gt 2000 ]; then tail -n 1000 "$LOG" > "$LOG.t" && mv "$LOG.t" "$LOG"; fi
[ "$CODE" = "200" ] || exit 1