# Design: AWS deployment

## Topology
```
Internet ──80/443──▶ EIP ─▶ EC2 t4g.medium (Ubuntu 24.04 ARM, Docker)
                              ├─ caddy (TLS, Let's Encrypt) ─▶ growth-api:8080, n8n:5678
                              ├─ growth-api (FastAPI)  ─▶ postgres:5432
                              ├─ n8n                   ─▶ growth-api (x-api-key)
                              └─ backup (nightly pg_dump → ./backups) ─cron─▶ S3 backups/
Terraform ─▶ S3 releases/app-<md5>.zip ─▶ SSM Run Command ─▶ /opt/vq/remote_deploy.sh
SSM Parameter Store /vyomquant-growth/* ─▶ .env (600) at deploy time
```

## Key decisions
- **Single instance + Docker Compose** instead of ECS: n8n and Postgres need persistent disk, and the load is
  tiny. Moving to ECS/RDS later is possible without code changes.
- **Graviton (ARM)**: cheaper per vCPU; all images (postgres, n8n, caddy, python) publish arm64.
- **No SSH**: SSM Session Manager for shell, SSM Run Command for deploys.
- **Releases via S3**: no Git credentials on the server; every release is an immutable, versioned zip.
- **Secrets in SSM**: Terraform generates internal secrets; third-party keys are written by the user's own
  CLI session, so they never touch Terraform state, chat history or the repo.

## Files
- `infra/aws/*.tf`: infrastructure. `user_data.sh.tftpl`: first boot. `remote_deploy.sh`: every deploy.
- `scripts/aws_set_secrets.sh`, `scripts/aws_deploy.sh`: operator entry points.

## Cost (approximate, on-demand)
EC2 t4g.medium + 30 GB gp3 + public IPv4 + S3: roughly USD 30–40/month. Verify with the AWS Pricing
Calculator for ap-south-1 before applying.
