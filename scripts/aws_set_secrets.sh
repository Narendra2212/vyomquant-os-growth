#!/usr/bin/env bash
# Stores third-party API keys in SSM Parameter Store (SecureString). Nothing is written to disk or Terraform state.
# Usage: scripts/aws_set_secrets.sh [region]   (re-run any time to update a value; Enter skips a key)
set -euo pipefail
REGION="${1:-ap-south-1}"; P="/vyomquant-growth"
KEYS=(ANTHROPIC_API_KEY SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASSWORD SMTP_FROM YOUTUBE_API_KEY
      TELEGRAM_BOT_TOKEN TELEGRAM_CHANNEL_ID TELEGRAM_FOUNDER_CHAT_ID
      FB_PAGE_ID FB_PAGE_TOKEN DISCORD_WEBHOOK_URL DEVTO_API_KEY)
for k in "${KEYS[@]}"; do
  read -r -s -p "$k (Enter to skip): " v; echo
  [ -z "$v" ] && continue
  aws ssm put-parameter --region "$REGION" --name "$P/$k" --type SecureString --value "$v" --overwrite >/dev/null
  echo "  saved $k"
done
echo "Done. Apply with: scripts/aws_deploy.sh"
