# Kiro prompt: deploy VyomQuant Growth OS on AWS

Open this repository in Kiro (Windows), start a new chat, and paste everything inside the box below.
Kiro follows the steering rules in `.kiro/steering/`, so it will stop for your approval before creating
anything and will never ask you to paste API keys into chat.

---

```text
Deploy the VyomQuant Growth OS in this repository to my AWS account and complete the full setup so my
team (5-10 people) and I can use it from a browser at a domain or URL. Use the PowerShell path in
infra/powershell (AWS CLI v2, no Terraform). Follow .kiro/steering/*.md and
.kiro/specs/aws-deployment-powershell/tasks.md. Work in my Windows PowerShell terminal.

GOAL
- One AWS Graviton server (ap-south-1) running growth-api, n8n, PostgreSQL, Caddy (HTTPS) and nightly backups.
- HTTPS at my domain, or at automatic sslip.io URLs if I don't have one yet.
- I can sign in as owner, invite my team with roles, and every integration has its keys.

STEP 1 - ASK ME FOR THESE INPUTS (one message, show defaults; I'll reply in one go)
  AWS profile / region ............ default: current profile, ap-south-1
  Growth domain ................... e.g. growth.vyomquant.in, or "auto" for growth.<ip>.sslip.io
  n8n domain ...................... e.g. n8n.vyomquant.in, or "auto"
  Route53 hosted zone id .......... only if my domain's DNS is in Route53, else empty
  Owner email + name .............. my sign-in for the dashboard
  Company legal name + city ....... used in the creator agreement
  Budget alert email + monthly USD  optional, default 60
  Instance type / disk ............ default t4g.medium / 30 GB
Then write infra/powershell/settings.json (git-ignored) from settings.example.json with my answers
(GrowthDomain/N8nDomain may be "auto"; AdminUser = owner email; OwnerName = owner name).

STEP 2 - PREFLIGHT (report results, fix what you can)
- aws --version (v2), aws sts get-caller-identity (show account id + region), $PSVersionTable.PSVersion.
- Run the test suite exactly as described in .kiro/steering/growth-os.md (Docker Desktop for Postgres).
  All tests must pass before continuing.

STEP 3 - DRY RUN AND MY APPROVAL
- Run .\infra\powershell\Deploy-GrowthOS.ps1 -WhatIf
- Summarise every resource it will create and the estimated monthly cost. STOP until I reply "approve".

STEP 4 - SECRETS (I do this myself)
- Tell me to run .\infra\powershell\Set-GrowthSecrets.ps1 in my own terminal and list which keys I need
  (table below). Never ask for, print or log any key value.
- Afterwards confirm only the parameter NAMES that exist:
  aws ssm get-parameters-by-path --path /vyomquant-growth --query "Parameters[].Name" --output table
- Required for core features: XAI_API_KEY, SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, SMTP_FROM.
  Tell me which optional ones are missing and what each would enable.

STEP 5 - DEPLOY
- Run .\infra\powershell\Deploy-GrowthOS.ps1 (first run waits 5-10 min for first boot).
- If I use my own domain without Route53: show me the two A records it prints, wait until both resolve
  (Resolve-DnsName), then re-run the script so it verifies HTTPS.
- If anything fails: read the output, check /var/log/vq-bootstrap.log via
  aws ssm send-command (never SSH), fix the cause in the repo if it is a code problem, and re-run.

STEP 6 - VERIFY (report a table)
- https://<growth>/health = 200, /login = 200, /admin redirects to /login when signed out,
  /join = 200, https://<n8n>/ = 200, valid TLS certificate on both names.

STEP 7 - HAND-OFF CHECKLIST (tell me exactly what to click; you cannot do these for me)
1. Get my owner password in MY terminal:
   aws ssm get-parameter --name /vyomquant-growth/ADMIN_PASSWORD --with-decryption --query Parameter.Value --output text
   Sign in at https://<growth>/login, then change the password at /account.
2. Invite the team at https://<growth>/admin/team (name, email, role: owner/admin/editor/viewer),
   copy each one-time link (valid 7 days) and send it privately.
3. Open https://<n8n>, create the n8n owner account. Workflows are imported but inactive.
   Attach X and LinkedIn credentials (09a, 09b), run "Test workflow" on each, activate per docs/launch-runbook.md.
4. Generate the launch copy kit: open https://<growth>/admin/launch and click "Generate copy kit".
5. Connect the VyomQuant product: in the VyomQuant backend's deployment, set
   GROWTH_API_URL=https://<growth>, and PRODUCT_WEBHOOK_SECRET + GROWTH_API_KEY by REFERENCING the SSM
   parameters /vyomquant-growth/PRODUCT_WEBHOOK_SECRET and /vyomquant-growth/GROWTH_API_KEY (e.g. ECS task
   definition "secrets" valueFrom the parameter ARN) instead of copying values. Then add the event and referral
   code from README "Product integration".

RULES
- Never run Deploy-GrowthOS.ps1 without -WhatIf before I approve. Never open port 22 or create key pairs.
- Never put secrets in files, chat, commits or command output. Never commit settings.json.
- Changes to this repo go through tests first. Keep the compliance gate and sign-in protections intact.
- At the end, give me: the URLs, what is done, what I still need to do, and the monthly cost estimate.
```

---

## Every setting and where its value comes from

The server's `.env` is rebuilt on every deploy: it starts from `.env.example` and then **any SSM parameter
`/vyomquant-growth/<NAME>` overrides the line with the same name**. To change any setting later:
`aws ssm put-parameter --name /vyomquant-growth/<NAME> --value <value> --type String --overwrite`, then re-run the deploy.

### Generated automatically (SSM SecureString, never shown)
| Name | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | Database password |
| `GROWTH_API_KEY` | Key n8n and your product use to call the growth API |
| `GROWTH_SECRET` | Signs unsubscribe links |
| `ADMIN_PASSWORD` | First owner password (change after first sign-in) |
| `PRODUCT_WEBHOOK_SECRET` | Signs events from the VyomQuant backend |

### From `settings.json` (SSM String)
| Name | From setting |
|---|---|
| `GROWTH_DOMAIN`, `N8N_DOMAIN` | `GrowthDomain`, `N8nDomain` (or the sslip.io names when `auto`) |
| `GROWTH_PUBLIC_URL` | `https://` + growth domain (used in invite, contract and unsubscribe links) |
| `APP_URL` | `AppUrl` (where creator links send people) |
| `ADMIN_USER`, `ADMIN_NAME` | `AdminUser` (owner email), `OwnerName` |
| `COMPANY_LEGAL_NAME`, `COMPANY_JURISDICTION_CITY` | Creator agreement |
| `GROWTH_API_URL` | Internal address n8n uses (`http://growth-api:8080`) |

### Entered by you with `Set-GrowthSecrets.ps1` (SSM SecureString)
| Name | Needed for | Where to get it |
|---|---|---|
| `XAI_API_KEY` | All drafting, scoring, reports (**required**) | console.x.ai → API Keys (load credits first) |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | Sending outreach, lifecycle and creator emails (**required**) | Your mail provider (Zoho, Google Workspace, SES, Brevo). Use a separate, warmed-up outreach domain |
| `YOUTUBE_API_KEY` | Creator discovery | Google Cloud → enable YouTube Data API v3 → API key |
| `TELEGRAM_BOT_TOKEN` | Alerts, weekly report, channel posts | @BotFather |
| `TELEGRAM_CHANNEL_ID` | Auto-posting to your channel | e.g. `@vyomquant` (bot must be channel admin) |
| `TELEGRAM_FOUNDER_CHAT_ID` | Your private alerts | Message @userinfobot |
| `FB_PAGE_ID`, `FB_PAGE_TOKEN` | Facebook Page posting | Meta for Developers → long-lived Page token |
| `DISCORD_WEBHOOK_URL` | Discord posting | Channel → Integrations → Webhooks |
| `DEVTO_API_KEY` | Dev.to articles | dev.to → Settings → Extensions |

X and LinkedIn are connected inside n8n (OAuth), not here.

### Defaults you can tune later (from `.env.example`)
| Name | Default | Meaning |
|---|---|---|
| `XAI_MODEL` / `XAI_MODEL_FAST` | `grok-4.3` / `grok-4.20-0309-non-reasoning` | Models for writing / quick tasks. Not the flagship: `grok-4.7` measured 33x the cost of the non-reasoning model on the same draft, because reasoning tokens are billed as output and ignore `max_output_tokens` |
| `DAILY_SEND_CAP` | 40 | Max emails per day (start at 20 while warming up) |
| `MIN_CREATOR_SCORE` | 60 | Minimum fit score before outreach |
| `AUTO_APPROVE_ACTIVATION` | false | Send lifecycle emails without approval |
| `AFF_TIERS` | `0:20,10:30,25:40` | Creator revenue-share tiers |
| `AFF_RECURRING_MONTHS` / `AFF_COOKIE_DAYS` / `AFF_HOLD_DAYS` | 12 / 60 / 30 | Commission duration, attribution window, refund hold |
| `AFF_MIN_PAYOUT_INR` | 1000 | Minimum creator payout |
| `TDS_RATE` / `TDS_THRESHOLD_INR` | 0.02 / 20000 | Confirm with your CA |
| `REF_REFEREE_DISCOUNT_PCT` / `REF_QUALIFY_DAYS` / `REF_MAX_REWARDS_PER_YEAR` | 20 / 14 / 12 | User referral program |
| `SESSION_DAYS` | 14 | How long a team sign-in lasts |
| `DISPLAY_TZ` | Asia/Kolkata | Timezone for dashboards and scheduling |
| `FB_GRAPH_VERSION` | v21.0 | Set to Meta's current Graph API version |

### For the VyomQuant product (set in its own deployment)
| Name | Value |
|---|---|
| `GROWTH_API_URL` | `https://<growth-domain>` |
| `PRODUCT_WEBHOOK_SECRET` | Reference SSM `/vyomquant-growth/PRODUCT_WEBHOOK_SECRET` |
| `GROWTH_API_KEY` | Reference SSM `/vyomquant-growth/GROWTH_API_KEY` (referral endpoints) |
