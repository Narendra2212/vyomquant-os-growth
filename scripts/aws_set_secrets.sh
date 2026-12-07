#!/usr/bin/env bash
# Stores third-party API keys in SSM Parameter Store (SecureString). Nothing is written to disk or Terraform state.
# Usage: scripts/aws_set_secrets.sh [region]   (re-run any time to update a value; Enter skips a key)
set -euo pipefail
REGION="${1:-ap-south-1}"; P="/vyomquant-growth"
# The *_PUBLISH_ENABLED flags are not secrets, but they have to live here anyway: the deployed
# .env is seeded from .env.example (see infra/aws/remote_deploy.sh), where every connector is
# false by default, and SSM is the only thing that overrides it. Without them in this list there
# is no way to switch a platform on for a deployment, and a redeploy would silently turn it off
# again. Enter "true" to enable; press Enter to skip and leave the safe default.
KEYS=(XAI_API_KEY SMTP_HOST SMTP_PORT SMTP_USER SMTP_PASSWORD SMTP_FROM YOUTUBE_API_KEY
      SOCIAL_SECRET_KEY
      TELEGRAM_BOT_TOKEN TELEGRAM_CHANNEL_ID TELEGRAM_FOUNDER_CHAT_ID
      TELEGRAM_PUBLISH_ENABLED REDDIT_PUBLISH_ENABLED X_PUBLISH_ENABLED DISCORD_ENABLED
      REDDIT_COMMERCIAL_APPROVAL_STATUS X_USD_PER_POST X_USD_PER_POST_WITH_LINK
      FACEBOOK_ENABLED THREADS_ENABLED INSTAGRAM_ENABLED FB_GRAPH_VERSION
      FB_APP_ID FB_APP_SECRET
      THREADS_USER_ID THREADS_ACCESS_TOKEN
      INSTAGRAM_USER_ID INSTAGRAM_ACCESS_TOKEN INSTAGRAM_GRAPH_HOST
      FB_PAGE_ID FB_PAGE_TOKEN DISCORD_WEBHOOK_URL DEVTO_API_KEY
      BLUESKY_ENABLED BLUESKY_HANDLE BLUESKY_APP_PASSWORD BLUESKY_PDS
      MASTODON_ENABLED MASTODON_INSTANCE MASTODON_ACCESS_TOKEN
      LINKEDIN_ENABLED LINKEDIN_AUTHOR_URN LINKEDIN_ACCESS_TOKEN LINKEDIN_API_VERSION
      DEVTO_ENABLED AUTOPILOT_ENABLED AUTOPILOT_MAX_PER_TICK
      YOUTUBE_ENABLED YOUTUBE_CLIENT_ID YOUTUBE_CLIENT_SECRET YOUTUBE_REFRESH_TOKEN
      YOUTUBE_PRIVACY YOUTUBE_CATEGORY_ID X_COMMUNITY_ID PEXELS_API_KEY CAROUSEL_HANDLE)
for k in "${KEYS[@]}"; do
  read -r -s -p "$k (Enter to skip): " v; echo
  [ -z "$v" ] && continue
  aws ssm put-parameter --region "$REGION" --name "$P/$k" --type SecureString --value "$v" --overwrite >/dev/null
  echo "  saved $k"
done
echo "Done. Apply with: scripts/aws_deploy.sh"
