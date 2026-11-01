# Requirements: Deploy VyomQuant Growth OS to AWS

## Introduction
Deploy the Growth OS (growth-api, n8n, PostgreSQL, Caddy, nightly backups) to a single AWS Graviton
instance in ap-south-1 with HTTPS, encrypted secrets, off-server backups and repeatable deploys, so
the founder can go from zero to running in one day.

## Requirement 1: Infrastructure
**User story:** As the founder, I want the whole stack created from code, so setup is repeatable and reviewable.
1.1 WHEN the user approves the Terraform plan THE SYSTEM SHALL create one EC2 t4g.medium (Ubuntu 24.04 ARM, encrypted gp3, IMDSv2), an Elastic IP, a security group allowing only 80/443, an S3 bucket (private, encrypted, versioned) and an IAM instance profile.
1.2 THE SYSTEM SHALL NOT open port 22 or create SSH key pairs.
1.3 IF a Route53 zone id is provided THEN THE SYSTEM SHALL create A records for the growth and n8n domains; otherwise it SHALL print the records to create.
1.4 THE SYSTEM SHALL create a monthly AWS Budget alert when an alert email is provided.

## Requirement 2: Secrets
2.1 THE SYSTEM SHALL generate database, API, admin, webhook and signing secrets randomly and store them only as SSM SecureString parameters.
2.2 Third-party keys SHALL be entered by the user via `scripts/aws_set_secrets.sh`, never through chat, files or Terraform variables.
2.3 THE instance SHALL build its `.env` from SSM at deploy time with file mode 600.

## Requirement 3: Deploy
3.1 WHEN `scripts/aws_deploy.sh` runs THE SYSTEM SHALL upload the current code as a release and deploy it over SSM Run Command.
3.2 THE first deploy SHALL import all n8n workflows (inactive); later deploys SHALL only re-import with `--import-workflows`.
3.3 THE deploy SHALL seed launch platforms and partners idempotently.

## Requirement 4: Verification
4.1 AFTER deploy THE SYSTEM SHALL verify: `/health` 200, `/join` 200, `/approvals` 401 without login, n8n reachable, valid TLS on both domains.
4.2 THE SYSTEM SHALL report the results and the remaining manual steps.

## Requirement 5: Backups
5.1 Postgres SHALL be dumped nightly and synced to `s3://<bucket>/backups/`, expiring after 90 days.
