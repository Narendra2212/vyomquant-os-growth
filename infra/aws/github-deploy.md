# Deploying from GitHub on every push to main

`.github/workflows/deploy.yml` deploys `main` to the host that serves **growth.vyomquant.in**:
the Lightsail instance **`vq-growth-2gb`** (16.4.71.123, ap-south-1). It needs no secrets in GitHub.

```
push to main
  └─ check   import the app, apply every migration twice, run the fast test gate
  └─ deploy  GitHub OIDC → assume role GitHubActionsGrowthDeploy
             → ssm send-command VyomQuantGrowthDeployLightsail → mi-038c510a456e106e6
                 └─ /srv/vq/app/scripts/deploy.sh   (as ubuntu)
                      dump every database → fast-forward to origin/main → rebuild → health
             → curl https://growth.vyomquant.in/health
```

## What is set up in AWS (account 273709947018)

| Piece | Name | Purpose |
|---|---|---|
| SSM hybrid node | `mi-038c510a456e106e6` (`vq-growth-2gb`) | Lets Run Command reach the Lightsail host. The agent is the `amazon-ssm-agent` snap; its role is `VyomQuantLightsailSSM` (AmazonSSMManagedInstanceCore). |
| SSM document | `VyomQuantGrowthDeployLightsail` | [`VyomQuantGrowthDeployLightsail.ssm.yaml`](VyomQuantGrowthDeployLightsail.ssm.yaml). No parameters, so it can only run the deploy script already on the host. |
| OIDC provider | `token.actions.githubusercontent.com` | GitHub's sign-in, audience `sts.amazonaws.com`. |
| IAM role | `GitHubActionsGrowthDeploy` | Trusts only this repository's `production` environment (subject `repo:Narendra2212@126683513/vyomquant-os-growth@1441773876:environment:production`, GitHub's ID-pinned form, or the older name-only form). Inline policy `deploy-lightsail`: `ssm:SendCommand` on that one document and that one node, plus read-only `GetCommandInvocation`/`ListCommandInvocations`/`DescribeInstanceInformation`/`DescribeDocument`. |

Nothing has to be added in GitHub. Optional repository variables override the defaults:
`DEPLOY_ROLE_ARN`, `DEPLOY_INSTANCE_ID`, `AWS_REGION`. To require a manual approval before each
deploy, add a required reviewer to the `production` environment (Settings → Environments).

## Deploying by hand

```bash
aws ssm send-command --region ap-south-1 --instance-ids mi-038c510a456e106e6 \
  --document-name VyomQuantGrowthDeployLightsail --timeout-seconds 1800
```

or, on the host itself: `/srv/vq/app/scripts/deploy.sh` (add `--dry-run` to see what it would do).

## If the deploy fails

* **Host not Online** — `sudo snap services amazon-ssm-agent` on the instance (Lightsail
  browser SSH), then `sudo snap restart amazon-ssm-agent`.
* **"the checkout has local modifications"** — someone edited a tracked file on the server.
  `cd /srv/vq/app && git status`, then commit, stash or discard it.
* **Health check failed** — nothing is rolled back automatically, because migrations have already
  run. `deploy.sh` prints the previous commit and the rollback commands; the pre-deploy dumps are
  in `/srv/vq/app/backups/` (and copied to S3 by `scripts/upload-backup.sh`).

## History

The first version of this workflow uploaded a release zip and ran `VyomQuantGrowthDeploy` on the
EC2 instance `i-0e56f710bca007605`, using access keys of the `github-actions` IAM user
(`scripts/aws_github_deploy_setup.sh`). DNS for growth.vyomquant.in does not point at that
instance, so those deploys never reached users. That instance has been stopped; the document,
the `growth-github-deploy` policy and the `growth-deployers` group are left in place, unused.
