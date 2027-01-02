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

<!-- BEGIN GENERATED PRODUCTS -->

## Integrated products

This repository **configures and connects** products. It does not install them. Every
product below runs elsewhere and is reached over an origin supplied by an environment
variable, which is why `docker-compose.yml` has five services and the registry has
nineteen entries.

Integration depth, per product:

- **Built in** - Growth OS renders the product data on its own page.
- **Opens in product** - Growth OS shows readiness and hands off to the product UI.
- **Planned** - recorded in the backlog. No probe, no route, no credential.

| Product | Depth | Pinned version | Vendored directory | Upstream |
| --- | --- | --- | --- | --- |
| Chatwoot | Built in | `v4.19.1` | _external_ | [source](https://github.com/chatwoot/chatwoot) |
| listmonk | Built in | `v7.0.0-beta.1` | `listmonk-master/` | [source](https://github.com/knadh/listmonk) |
| Mautic | Built in | `7.2.2` | `mautic-7.x/` | [source](https://github.com/mautic/mautic) |
| n8n | Built in | `2.44.7` | _external_ | [source](https://github.com/n8n-io/n8n) |
| Postmill | Built in | `1.3.0` | `postmill-app-main/` | [source](https://github.com/postmill-ai/postmill-app) |
| Sentry | Built in | `26.10.0` | `sentry-master/` | [source](https://github.com/getsentry/sentry) |
| Twenty CRM | Built in | `0.2.1` | `twenty-main/` | [source](https://github.com/twentyhq/twenty) |
| PostHog | Opens in product | `untagged-selfhost` | `posthog-master/` | [source](https://github.com/PostHog/posthog) |
| Activepieces | Planned | `0.93.0` | `activepieces-main/` | [source](https://github.com/activepieces/activepieces) |
| GlitchTip | Planned | `6.2` | `glitchtip-master/` | [source](https://gitlab.com/glitchtip/glitchtip) |
| Metabase | Planned | `v0.64.2` | `metabase-master/` | [source](https://github.com/metabase/metabase) |
| Novu | Planned | `v2.2.0` | `novu-next/` | [source](https://github.com/novuhq/novu) |
| OpenEnrich | Planned | `0.1.0` | `openenrich-main/` | [source](https://github.com/openenrich/openenrich) |
| OpenTelemetry Collector | Planned | `v1.70.0` | `opentelemetry-collector-main/` | [source](https://github.com/open-telemetry/opentelemetry-collector) |
| Plausible analytics | Planned | `v3.2.0` | `analytics-master/` | [source](https://github.com/plausible/analytics) |
| Postiz | Planned | `1.0.0` | `postiz-app-main/` | [source](https://github.com/gitroomhq/postiz-app) |
| Temporal | Planned | `v1.31` | `temporal-main/` | [source](https://github.com/temporalio/temporal) |
| Uptime Kuma | Planned | `3.0.0-beta.0` | `uptime-kuma-master/` | [source](https://github.com/louislam/uptime-kuma) |
| Windmill | Planned | `1.850.0` | `windmill-main/` | [source](https://github.com/windmill-labs/windmill) |

### Re-obtaining a vendored tree

The vendored trees are excluded from version control. This table is the only record of
which version each integration targets, so recover a tree with:

```bash
git clone <upstream-url> <vendored-directory>
cd <vendored-directory>
git checkout <pinned-version>
```

Two entries are marked _external_ and have no tree to recover: Chatwoot was never
vendored, and the root `n8n/` directory holds first-party generated workflows rather
than n8n source.

One version is not a version. PostHog is pinned `untagged-selfhost` because
PostHog does not publish tagged releases for self-hosted deployments; pin a Docker
image digest instead if you need reproducibility there.

### Heavy products

These five each need a separately sized host. Transcribe the minimum memory from the
cited page rather than trusting a number copied from here, since upstream changes it:

| Product | Minimum memory | Source |
| --- | --- | --- |
| Metabase | _see source_ | <https://www.metabase.com/docs/latest/installation-and-operation/running-metabase-on-docker> |
| PostHog | _see source_ | <https://posthog.com/docs/self-host> |
| Sentry | _see source_ | <https://develop.sentry.dev/self-hosted/> |
| Temporal | _see source_ | <https://docs.temporal.io/self-hosted-guide/deployment> |
| Windmill | _see source_ | <https://www.windmill.dev/docs/advanced/self_host> |

Do not place any of these on the Growth OS instance without capacity testing.

### Onboarding the next product

1. Read its version out of the tree and record it, before touching the tree.
2. Add a `RegistryEntry` in `growth_api/app/registry.py`.
3. For a probe or actions, add the connector and catalog entries.
4. Run `python scripts/sync_env_example.py` and this script.
5. Add tests. Startup validation rejects an incomplete entry.

The sidebar needs no edit: it is generated from the registry.

### Secrets

Credentials come only from the process environment. `.env.example` lists every variable
the registry declares, with empty values. For production put each one in AWS SSM
Parameter Store under `/<Project>/<KEY>` as a `SecureString`:

```powershell
aws ssm put-parameter --name "/vyomquant-growth/<KEY>" --type SecureString `
  --value "<value>" --overwrite --region ap-south-1
```

Never read a SecureString value back into a terminal or a log. Growth OS renders
variable *names* when configuration is missing, never values, and never the configured
base URLs.

<!-- END GENERATED PRODUCTS -->


## AI company

52 AI agents in 15 departments work on tasks from the board, under **AI Company** in the admin. Each task has its own
agent. Results are checked before a task completes, and a person approves each change outside this system. No agent can
trade, move money, deploy or read secrets.

**It is off by default.** To turn it on, follow [ROLLOUT_AND_ROLLBACK.md](docs/ai-company-os/ROLLOUT_AND_ROLLBACK.md).
What is and is not finished is in
[IMPLEMENTATION_CHECKLIST.md](docs/ai-company-os/IMPLEMENTATION_CHECKLIST.md). Start reading at
[ARCHITECTURE.md](docs/ai-company-os/ARCHITECTURE.md); for daily use, see the
[runbook](docs/ai-company-os/OPERATIONS_RUNBOOK.md).

## Live deployment (AWS Lightsail)

Growth OS runs on one Lightsail instance in `ap-south-1`, serving `growth.vyomquant.in` over
HTTPS. Caddy terminates TLS with a Let's Encrypt certificate it obtains and renews itself.

| Resource | Name or value |
| --- | --- |
| Instance | `vq-growth-2gb`, Ubuntu 24.04, 2 GB / 2 vCPU, `ap-south-1a` |
| Static IP | `16.4.71.123` |
| Compose file | `docker-compose.lean.yml`, seven services: Postgres, growth-api, Caddy, backup, listmonk, n8n, uptime-kuma |
| Memory headroom | 1.9 GB total, ~1.1 GB in use, ~380 MB of swap already consumed. **Do not add a renderer here** |
| Application directory | `/srv/vq/app` |
| Backup bucket | `s3://vq-growth-backups-273709947018`, prefixes `postgres/` and `env/`, AES256, 90-day expiry |
| Backup credential | IAM user `vq-growth-backup`, `s3:PutObject` only |
| Cost | about USD 12.10 per month |

DNS is at GoDaddy rather than Route 53: a `growth` A record points at the static IP. Nothing
in this repository manages DNS, and the apex `vyomquant.in` is untouched.

The backup credential is deliberately write-only. The server can deposit a dump and cannot
list, read or delete one, so losing the instance cannot take the backup history with it.
### Operating it

    ssh -i ~/.ssh/vq-growth-key.pem ubuntu@16.4.71.123

Deploying a new commit. The server holds a read-only deploy key, so it can pull and can never
push:

    cd /srv/vq/app
    GIT_SSH_COMMAND="ssh -i ~/.ssh/gh_deploy -o IdentitiesOnly=yes" git pull
    docker compose -f docker-compose.lean.yml up -d --build

Status, logs and an on-demand backup:

    docker compose -f docker-compose.lean.yml ps
    docker compose -f docker-compose.lean.yml logs --tail 50 growth-api
    /srv/vq/app/scripts/upload-backup.sh

`.env` sits at `/srv/vq/app/.env` at mode 600 and is never committed. It is read when a
container starts, so an edit needs `docker compose ... up -d` before it takes effect.

A cron entry runs the upload at 22:00 UTC, an hour after the dump the backup container takes
at 21:00 UTC, and appends to `/home/ubuntu/vq-backup.log`.

`scripts/pg-backup.sh` dumps role globals and all three databases, because `growth` alone
would lose listmonk subscribers and n8n workflows. `scripts/upload-backup.sh` then copies
those dumps and an AES-256 copy of `.env` to S3. `.env` is encrypted because it carries
`N8N_ENCRYPTION_KEY`, the only key that can decrypt the credentials inside the n8n dump.
The passphrase is `/srv/vq/.backup-pass` at mode 600. Keep a copy off the host, or losing
the host leaves every `.env` backup unreadable.
### Hardening in place

SSH accepts keys only, with password authentication disabled. fail2ban watches the sshd jail
and bans an address for an hour after five failures in ten minutes. Unattended security
upgrades are enabled. A 2 GB swap file absorbs spikes.

Port 22 is open to every address rather than pinned to one, because the operator's ISP rotates
its address and a pinned rule locked us out mid-deployment. Pin it in the Lightsail console if
the operator gets a stable address.

### Creator row isolation

The creator portal at `GET /p/{token}` is addressed by a token rather than by a login, so a single
code path carries its isolation: `scope.py`, the Scoped_Accessor, is the enforcement mechanism this
feature ships. `ScopedAccessor.for_token` is its only constructor and returns `None` when a token
does not resolve to exactly one affiliate, so no instance exists without a resolved affiliate, and
every creator-readable query it issues carries `WHERE affiliate_id = %s`. `portal.py` renders the
page and does not import `db`, so it holds no database handle to issue an unscoped query with. The
boundary is then a fact about the import graph that a test asserts, rather than a convention a
reviewer has to catch.

Row-level security on the creator-readable tables is the upgrade path, and it is not in place.
`rolsuper` and `rolbypassrls` bypass RLS unconditionally, and `growth-api` connects as `growth`, the
`POSTGRES_USER` the Postgres image creates as the cluster superuser and the owner of every table
`migrate.run()` creates. Policies added today would be bypassed on every query and would buy
nothing. Connecting as a non-superuser role holding neither attribute is the prerequisite, and an
owning role needs `FORCE ROW LEVEL SECURITY` per table on top of that. The connection-role change is
the work, which is why this is an upgrade path and not a switch to flip.

The two layers are defence in depth, not substitutes. Scoped_Accessor stops a creator-readable query
from being written without its predicate. RLS would stop a query written without one from returning
another creator's rows even so.

### Scheduled work

n8n is the only scheduler, as `main.py` intends: "n8n schedules and triggers; this service
holds the logic". Cron drove five of these endpoints while n8n lacked its Telegram
credentials; those entries were deleted, not disabled, when the workflows took over, because
a job driven from both places would draft, report and pay out twice a day.

| Driver | Jobs |
| --- | --- |
| n8n | ten active workflows: 01, 02, 04, 05, 06, 08, 10, 11, 12, 13 |
| cron (UTC) | the backup upload, and nothing else |
| neither | `/send/approved`, disabled on purpose because outbound mail is irreversible |

`scripts/n8n-import.sh` loads `n8n/workflows/*.json` into the running instance. It skips any
name already present, so it is safe to re-run, and it imports everything inactive because
activating a schedule trigger starts firing real jobs.

Workflows read twelve variables through `$env`, listed one by one on the n8n service rather
than loaded with `env_file`. Expression access to the environment is enabled, so any workflow
can read all of it; handing n8n the whole `.env` would also hand over `XAI_API_KEY`,
`POSTGRES_PASSWORD` and `ADMIN_PASSWORD`.

`N8N_BLOCK_ENV_ACCESS_IN_NODE` is pinned to `false` because n8n has announced that default
will flip to `true`, which would break all seventeen at once. `NODE_OPTIONS` pins
`--dns-result-order=ipv4first` because the host is dual-stack: the YouTube key is restricted
to the static IPv4, while the instance IPv6 changes whenever the instance is replaced.

### Automation not yet live

Seven of the seventeen workflows are inactive.

| Blocked on | Workflows |
| --- | --- |
| An IMAP credential in n8n | 07 Inbound replies |
| OAuth or a token per network | 09a X, 09b LinkedIn, 09c Facebook, 09d Discord, 09e Dev.to |
| Nothing, held back on purpose | 03 Send approved emails: outbound mail is irreversible |

### Verified at deployment

The stack survives a reboot with no operator action: swap remounts from `fstab`, all
containers return under `restart: unless-stopped`, and `/health` answers. A real `pg_dump` has
been taken and uploaded end to end, not simulated.
## Social publishing and content autopilot

**Start at `/admin/pipeline`** (sidebar: Content → Content pipeline). It walks the whole flow in
five steps: **Setup** (every platform key, the AI key, Veo, Pexels and carousel branding are
entered here, stored encrypted in `app_settings` and applied to the web app and the media worker
within a minute, no redeploy; YouTube, X and Reddit have a *Connect account* OAuth button; "Add,
verify and enable" creates a destination, checks it with the platform and records the posting
confirmation in one step), **Create** (generate text posts, a carousel or a narrated video now,
or manage scheduled plans), **Review**, **Publish** (automatic posting status, what goes out next,
the manual queue, failures) and **Results**. The one value that cannot be set in the UI is
`SOCIAL_SECRET_KEY`, because it is what encrypts the others. A value saved in the UI overrides the
server environment; clearing it restores the environment's value.

**Video engine.** Rendering (FFmpeg, edge-tts voice, fonts, Veo) runs on the media worker
(`docker compose -f docker-compose.worker.yml up -d --build`); the web host has no FFmpeg on
purpose. A running worker reports a heartbeat with its capabilities, which the Setup page shows,
and when `JOB_EXCLUDE_KINDS` is unset the web host automatically leaves render jobs to it.

**Automated publishing** (`growth_api/app/social/`): YouTube (long videos and Shorts), Instagram
(images, carousels, Reels), Facebook, Threads, X (timeline and Communities), Reddit (subreddits;
API mode needs Reddit's commercial approval, otherwise manual), Telegram, Discord, LinkedIn,
Bluesky, Mastodon and Dev.to. Each platform is off until its `<PLATFORM>_ENABLED` switch is
`true` and a credential is stored encrypted against a destination at `/admin/social` (needs
`SOCIAL_SECRET_KEY`). Every post passes the compliance and approval gate in `publishing.py`.

**Manual platforms**: WhatsApp Channels and TradingView Ideas have no publishing API, so content is
generated and approved here and posted by a person from `/admin/social/manual-queue`.

**Autopilot** (`/admin/autopilot`, `AUTOPILOT_ENABLED=true`) generates content on a weekly cadence
in three formats: *text* (a native post per platform), *carousel* (AI slide copy rendered to
branded images) and *video* (script → edge-tts voiceover → b-roll → FFmpeg render → SEO; the long
cut goes to YouTube and the vertical short to Shorts, Reels, Threads, X, Telegram and Discord).
Drafts land in the approval queue; only the organisation owner can mark a plan auto-approve, which
still approves through the gate and then schedules. Carousel and video plans need the worker
(`docker-compose.worker.yml`). Variables are listed in `.env.example`; set them with
`scripts/aws_set_secrets.sh`. TikTok and Pinterest are not implemented: both need a platform audit
or approval before API posts are public.

**Crypto News Intelligence Engine** (`/admin/crypto-news`, `growth_api/app/crypto_news/`):
discovers, normalizes, deduplicates, clusters, categorizes (20 categories + anti-false-positive
asset symbols), scores (separate Trend and VyomQuant Relevance scores with historical snapshots),
and tracks verification for crypto news from 24 pre-seeded Tier 1/Tier 2/topic RSS feeds. Syndicated
copies never inflate independent source counts or corroboration. Approved stories feed into the
existing content autopilot, draft compliance gate, and video pipeline (`video.create_project`).
Background jobs run on the existing PostgreSQL queue, triggered by `16_background_work.json` and
`17_crypto_news.json`. See `docs/crypto-news/` for architecture, API, config, operations, and tests.

