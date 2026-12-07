# Deploying from GitHub on every push to `main`

`.github/workflows/deploy.yml` runs on every push to `main` (and by hand from the Actions tab):

1. **check**: imports the app, applies every migration twice against a fresh PostgreSQL, and runs
   the fast test gate. A failure here stops the deploy before anything reaches AWS.
2. **deploy**: zips the commit (`git archive`, so no `.env`, backups or `.git`), uploads it to
   `s3://$DEPLOY_BUCKET/releases/<date>-<sha>.zip`, and runs the `VyomQuantGrowthDeploy` SSM
   document on the production instance. That document backs up every database, checks the dump
   is non-empty, and only then deploys the release with `remote_deploy.sh` and reports health.
   Finally the workflow checks that `https://growth.vyomquant.in/health` answers.

Deploys never overlap, and a running deploy is never cancelled. Nothing rolls back
automatically, because migrations may already have run. On failure the job log shows the
instance output, and the pre-deploy dump is in `/opt/vq/app/backups`.

## One-time setup

**Shortcut:** steps 1–3, the `SOCIAL_SECRET_KEY` parameter and a new access key are all done by
one script. Run it in AWS CloudShell (ap-south-1), which is already signed in as an administrator:

```bash
git clone https://github.com/Narendra2212/vyomquant-os-growth && cd vyomquant-os-growth
bash scripts/aws_github_deploy_setup.sh --new-key
```

It prints the three values to paste into GitHub (step 4). The manual steps follow.

Run steps 1–3 as an AWS administrator, from a shell with the AWS CLI.

1. **Register the deploy document.** Do this before granting permission to run it:

   ```bash
   aws ssm create-document --region ap-south-1 --name VyomQuantGrowthDeploy \
     --document-type Command --document-format YAML \
     --content file://infra/aws/VyomQuantGrowthDeploy.ssm.yaml
   ```

   After you change the YAML, publish it as a new version and make that the default:

   ```bash
   aws ssm update-document --region ap-south-1 --name VyomQuantGrowthDeploy \
     --document-format YAML --content file://infra/aws/VyomQuantGrowthDeploy.ssm.yaml \
     --document-version '$LATEST'
   ```

   ```bash
   aws ssm update-document-default-version --region ap-south-1 \
     --name VyomQuantGrowthDeploy --document-version <new version>
   ```

2. **Find the release bucket.** It is the bucket the instance already deploys from:

   ```bash
   cd infra/aws && terraform output -raw bucket
   ```

   You can also list it with `aws s3 ls | grep vyomquant-growth`.

3. **Give the `github-actions` IAM user exactly what the deploy needs.** Attach these three
   policies:
   - `infra/aws/least-privilege-proposal.policy.json`
   - `infra/aws/deploy-document.policy.json`
   - `infra/aws/release-upload.policy.json` (put the bucket name in place of
     `REPLACE_WITH_DEPLOY_BUCKET`)

   Together they allow running the deploy document only, only on that instance, and uploading
   only to `releases/`. If the user's access key was rotated or deleted, create a new one.

4. **Repository settings** (GitHub → Settings → Secrets and variables → Actions):
   - Secrets: `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (the `github-actions` key).
   - Variables: `DEPLOY_BUCKET` (from step 2). Optionally also `DEPLOY_INSTANCE_ID` (default
     `i-0e56f710bca007605`) and `AWS_REGION` (default `ap-south-1`).
   - Optional: under Settings → Environments → `production`, add yourself as a required
     reviewer. Each deploy then waits for one click.

5. **First deploy:** Actions → deploy → Run workflow, or push to `main`.

## Secrets the app reads

`remote_deploy.sh` builds `.env` from Parameter Store (`/vyomquant-growth/*`) on every deploy.
Put `SOCIAL_SECRET_KEY` there once. Every other platform key can then be entered in the app at
`/admin/pipeline/setup`.
