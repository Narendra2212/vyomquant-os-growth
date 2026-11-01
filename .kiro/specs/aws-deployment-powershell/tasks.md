# Implementation tasks: AWS deployment with PowerShell (no Terraform)

Use this spec OR `aws-deployment` (Terraform), never both against the same account: both manage
resources named `vyomquant-growth-*`.

- [ ] 1. Preflight
  - `aws --version` (CLI v2) and `aws sts get-caller-identity`. Report account and region.
  - PowerShell 7+ preferred (`$PSVersionTable.PSVersion`); Windows PowerShell 5.1 also works.

- [ ] 2. Tests
  - Run the test suite as described in `.kiro/steering/growth-os.md`. All must pass.

- [ ] 3. Settings
  - Run `.\infra\powershell\Deploy-GrowthOS.ps1` once: it creates `infra\powershell\settings.json` (git-ignored).
  - Ask the user for: domains, Route53 zone id (or empty), legal name, city, alert email. Fill in the file.

- [ ] 4. Dry run and approval
  - `.\infra\powershell\Deploy-GrowthOS.ps1 -WhatIf`. Summarise every "What if" line (resources to create).
  - STOP and wait for explicit user approval.

- [ ] 5. Secrets (user action)
  - Ask the user to run `.\infra\powershell\Set-GrowthSecrets.ps1` in their own terminal. Never ask for key values in chat.
  - Confirm parameter NAMES only: `aws ssm get-parameters-by-path --path /vyomquant-growth --query "Parameters[].Name"`.

- [ ] 6. Deploy
  - `.\infra\powershell\Deploy-GrowthOS.ps1`. First run creates everything and waits for first boot (5-10 min).
  - If DNS is not in Route53, ask the user to create the two A records it prints, then re-run (verification needs DNS).

- [ ] 7. Verify
  - The script checks `/health` 200, `/join` 200, `/approvals` 401 and n8n 200 over HTTPS. Report the table.

- [ ] 8. Hand-off
  - Same checklist as task 9 of `.kiro/specs/aws-deployment/tasks.md` (n8n owner, credentials, activate workflows, launch kit).
  - Every later update: `.\infra\powershell\Deploy-GrowthOS.ps1` (add `-ImportWorkflows` after workflow changes).
