# Implementation tasks

- [ ] 1. Preflight checks
  - Run `aws sts get-caller-identity` and `terraform -version` (needs >= 1.6). Report the account id and region.
  - If a budget alert email is used: ask the user to activate the `Project` cost allocation tag in Billing (it can take 24h to apply).
  - Confirm with the user: AWS account/region, growth domain, n8n domain, Route53 zone id (or "none"), company legal name, jurisdiction city, budget alert email.
  - _Requirements: 1.1, 1.3_

- [ ] 2. Run the test suite locally
  - Follow the test command in `.kiro/steering/growth-os.md`. All tests must pass before continuing.
  - _Requirements: 3.1_

- [ ] 3. Create `infra/aws/terraform.tfvars`
  - Copy from `terraform.tfvars.example` and fill in the confirmed values. It is git-ignored.
  - _Requirements: 1.1, 1.3, 1.4_

- [ ] 4. Plan and get approval
  - `cd infra/aws && terraform init && terraform validate && terraform plan -out=tfplan`
  - Summarise the resources to be created and the estimated monthly cost. STOP and wait for explicit approval.
  - _Requirements: 1.1, 1.2_

- [ ] 5. Apply infrastructure
  - `terraform apply tfplan`. Report outputs: public_ip, instance_id, urls, dns_records_needed.
  - If DNS is not in Route53, ask the user to create the A records, then poll `dig +short <domain>` until both resolve to public_ip.
  - _Requirements: 1.1, 1.3, 2.1_

- [ ] 6. Third-party secrets (user action)
  - Ask the user to run `scripts/aws_set_secrets.sh ap-south-1` in their own terminal. Do not request or display key values.
  - Confirm only which parameter NAMES exist: `aws ssm get-parameters-by-path --path /vyomquant-growth --query 'Parameters[].Name'`.
  - _Requirements: 2.2_

- [ ] 7. Deploy
  - Wait until `/var/log/vq-bootstrap.log` finishes on first boot (check via SSM: `tail -5 /var/log/vq-bootstrap.log`), then run `scripts/aws_deploy.sh` (approval rule applies because it runs terraform apply).
  - Show the last lines of the deploy output; it must end with `DEPLOY OK`.
  - _Requirements: 2.3, 3.1, 3.2, 3.3, 5.1_

- [ ] 8. Verify
  - `curl -s -o /dev/null -w '%{http_code}'` against: `https://<growth>/health` (200), `/join` (200), `/approvals` (401), `https://<n8n>` (200).
  - Check TLS: `curl -vI https://<growth> 2>&1 | grep -i "expire date"`.
  - _Requirements: 4.1, 4.2_

- [ ] 9. Hand-off checklist for the user
  - Open n8n, create the owner account; workflows are imported but inactive.
  - Attach X and LinkedIn credentials (workflows 09a, 09b), run "Test workflow" on each, activate per `docs/launch-runbook.md`.
  - Generate the launch kit: `POST /launch/kit` with the `x-api-key` header (read the key on the server via SSM Session Manager; never paste it in chat).
  - Admin password: `aws ssm get-parameter --name /vyomquant-growth/ADMIN_PASSWORD --with-decryption` in the user's own terminal.
  - _Requirements: 4.2_

- [ ] 10. Optional: Kiro hooks
  - Create a hook "on save of `growth_api/**/*.py` or `tests/**`: run the test suite".
  - Create a hook "on save of `scripts/build_workflows.py`: regenerate n8n workflows".
  - Create a manual hook "Deploy to AWS" that runs `scripts/aws_deploy.sh` after showing the plan.
