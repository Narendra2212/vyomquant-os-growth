---
inclusion: fileMatch
fileMatchPattern: ["infra/**", "scripts/aws_*.sh"]
---
# AWS infrastructure rules

- Region `ap-south-1` unless the user says otherwise. Two equivalent deploy paths exist: Terraform (`infra/aws/`)
  and PowerShell + AWS CLI (`infra/powershell/`). Use only the one the user chose; never mix them in one account.
- Never run `terraform apply`/`destroy` or `Deploy-GrowthOS.ps1` (without `-WhatIf`) before showing the plan or
  WhatIf summary and getting explicit user approval in chat. `scripts/aws_deploy.sh` runs apply too.
- No SSH, no port 22. Instance access is SSM Session Manager / Run Command only.
- Secrets: generated ones live in SSM SecureString (Terraform creates them). Third-party API keys are
  entered by the user running `scripts/aws_set_secrets.sh` in their own terminal. Never ask the user to
  paste API keys into chat, and never put them in `.tfvars`, Terraform variables or files.
- IAM stays least-privilege: the instance role may only read `/vyomquant-growth*` parameters, read
  `releases/*` and write `backups/*` in its own bucket. Flag any request that widens this.
- Keep IMDSv2 required and EBS encrypted.
