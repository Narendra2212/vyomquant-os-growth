# VyomQuant Growth OS — unified connector deployment patch

## What this patch does
- Adds configuration placeholders for all seven connectors: Postmill, Twenty, Chatwoot, PostHog, listmonk, Mautic, and n8n.
- Adds a safe PowerShell helper to append missing placeholders to `.env.example` without replacing existing values.
- Documents a single deployment path: configure secrets in AWS SSM, then run the existing `scripts/aws_deploy.sh`.

## Important boundary
This is a connector/deployment configuration patch, not a vendor installer. The current Compose stack contains Growth API, PostgreSQL, n8n, Caddy, and a backup container. The seven connector clients call configured service URLs; they do not install Postmill/Twenty/Chatwoot/PostHog/listmonk/Mautic. Those services must already be reachable at the configured URLs, or be deployed as separately sized services. Do not force Chatwoot and PostHog onto the current t4g.medium/4 GB instance without capacity testing.

## Apply (Windows PowerShell)
1. Extract this ZIP into the repository root `C:\Users\aa\Downloads\vyomquant-growth-os\vq-growth`.
2. Run:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\apply_unified_connector_config.ps1
   ```
3. Review `.env.example` and add real local values only to your ignored `.env` file (not `.env.example`).
4. For production, set each secret in AWS SSM Parameter Store under `/<Project>/<KEY>`, for example:
   ```powershell
   aws ssm put-parameter --name "/vyomquant-growth/POSTMILL_API_KEY" --type SecureString --value "<value>" --overwrite --region ap-south-1
   ```
   Repeat for the relevant keys; use `SecureString` for all credentials/tokens/passwords. Set base URLs as normal SSM String parameters if preferred.
5. Deploy through the existing pipeline from repo root:
   ```bash
   bash scripts/aws_deploy.sh
   ```
   This runs Terraform apply and then deploys through SSM. Review the Terraform plan and AWS account/region before approving in production; the current script uses `-auto-approve`.
6. After deploy, open the Growth OS integrations panel and verify each connector reports configured/healthy. A URL alone is not proof of valid credentials.

## Connector configuration names
- Postmill: `POSTMILL_BASE_URL`, `POSTMILL_API_KEY`
- Twenty: `TWENTY_BASE_URL`, `TWENTY_API_KEY`
- Chatwoot: `CHATWOOT_BASE_URL`, `CHATWOOT_API_TOKEN`, `CHATWOOT_ACCOUNT_ID`
- PostHog: `POSTHOG_BASE_URL`, `POSTHOG_PROJECT_TOKEN`
- listmonk: `LISTMONK_BASE_URL`, `LISTMONK_USERNAME`, `LISTMONK_TOKEN`
- Mautic: `MAUTIC_BASE_URL`, `MAUTIC_AUTH_MODE`, plus Basic or OAuth2 values
- n8n: `N8N_BASE_URL`, `N8N_API_KEY`

## Important deployment caveat to check before production
The current remote deploy script starts Compose after generating `.env` from SSM. Ensure all keys required by the connector code are included in the SSM path and verify that the remote deployment image includes the latest `growth_api` integration code. The deployment-context ZIP does not include the Growth API source, so this patch cannot verify the currently committed connector implementation or its tests.
