# The one permission still blocking a deploy

`infra/aws/least-privilege-proposal.policy.json` covers Parameter Store, the backup bucket and
`ssm:DescribeInstanceInformation`. Those now work: `aws ssm describe-instance-information`
returns `i-0e56f710bca007605`, where it used to be denied.

What is still denied is the action that actually runs the deploy:

```
$ aws ssm send-command --region ap-south-1 --instance-ids i-0e56f710bca007605 \
    --document-name AWS-RunShellScript --parameters "commands=echo probe-only"

AccessDeniedException: User: arn:aws:iam::273709947018:user/github-actions is not authorized
to perform: ssm:SendCommand on resource:
arn:aws:ec2:ap-south-1:273709947018:instance/i-0e56f710bca007605
because no identity-based policy allows the ssm:SendCommand action
```

`infra/powershell/Deploy-GrowthOS.ps1` drives the host entirely through
`ssm send-command` + `ssm get-command-invocation` (lines 421-433), and
`infra/aws/remote_deploy.sh` is the script those commands run. There is no SSH path by policy.
So without `ssm:SendCommand` nothing can be run on the instance: not the deploy, and not the
`pg_dump` that requirement 12.4 insists must succeed *before* a deploy.

That is why deployment has stayed blocked rather than being attempted.

---

## Read this before granting it

**`ssm:SendCommand` with `AWS-RunShellScript` is arbitrary shell on the instance.** It is not a
deploy permission; it is a remote-execution permission that happens to be used for deploying. The
`github-actions` user is a long-lived IAM user whose access key lives in CI, so granting this
makes a leaked CI credential equivalent to root on the production host.

Both options below are written out. **Option B is the one worth taking**, and Option A is here
because it is what the existing scripts expect and is a reasonable interim step if you want to
deploy today.

---

## Option A: the minimum that makes the current scripts work

`SendCommand` is one of the actions that authorises against *two* resources -- the instance and
the document -- so both ARNs are required or the call is still denied.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "RunDeployOnTheGrowthInstance",
      "Effect": "Allow",
      "Action": "ssm:SendCommand",
      "Resource": [
        "arn:aws:ec2:ap-south-1:273709947018:instance/i-0e56f710bca007605",
        "arn:aws:ssm:ap-south-1::document/AWS-RunShellScript"
      ]
    },
    {
      "Sid": "ReadBackTheResult",
      "Effect": "Allow",
      "Action": [
        "ssm:GetCommandInvocation",
        "ssm:ListCommandInvocations",
        "ssm:ListCommands"
      ],
      "Resource": "*"
    }
  ]
}
```

Notes on the scoping, because each narrowing is deliberate:

- The instance ARN is pinned, so this cannot reach any other instance in the account, including
  ones created later.
- `AWS-RunShellScript` is pinned, so it cannot invoke other documents.
- The read-back actions take `Resource: "*"` because command invocations are not addressable by
  ARN at the point you need to poll them. They are read-only.
- There is no `ssm:StartSession`. Run Command is enough for a scripted deploy and a shell
  session is a second, interactive way in that nothing here needs.

## Option B: a custom document, so the grant is "deploy" and not "any shell"

Register one SSM document that contains the deploy steps, and allow `SendCommand` only on *that*
document. The credential can then run the deploy and nothing else.

```json
{
  "Sid": "RunOnlyTheDeployDocument",
  "Effect": "Allow",
  "Action": "ssm:SendCommand",
  "Resource": [
    "arn:aws:ec2:ap-south-1:273709947018:instance/i-0e56f710bca007605",
    "arn:aws:ssm:ap-south-1:273709947018:document/VyomQuantGrowthDeploy"
  ]
}
```

The document wraps what `remote_deploy.sh` already does, with no caller-supplied commands:

```yaml
schemaVersion: '2.2'
description: Pull the pinned release and restart the Growth OS stack.
parameters:
  gitRef:
    type: String
    description: The commit or tag to deploy.
    allowedPattern: '^[0-9a-fA-F]{7,40}$|^v[0-9][0-9A-Za-z.\-]{0,30}$'
mainSteps:
  - action: aws:runShellScript
    name: deploy
    inputs:
      runCommand:
        - set -euo pipefail
        - cd /srv/vq/app
        - sudo -u postgres pg_dump -Fc growth > "/srv/vq/backups/pre-deploy-$(date -u +%Y%m%dT%H%M%SZ).dump"
        - git fetch --all --tags
        - git checkout '{{ gitRef }}'
        - bash infra/aws/remote_deploy.sh
```

`allowedPattern` on `gitRef` is the part that matters: without it the parameter is a shell
injection point and the document is Option A wearing a hat.

---

## Verifying the grant without deploying anything

```powershell
# Should print a command id rather than AccessDeniedException.
aws ssm send-command --region ap-south-1 --instance-ids i-0e56f710bca007605 `
  --document-name AWS-RunShellScript `
  --parameters "commands=echo probe-only" --query "Command.CommandId" --output text
```

Then read it back with `aws ssm get-command-invocation --command-id <id> --instance-id
i-0e56f710bca007605`. `echo probe-only` changes nothing on the host, so this is safe to run
before deciding to deploy.

## What is deployed right now

Established by probing which admin paths exist (404 = the route is not in the running image,
303 = it exists and is redirecting to sign-in):

| Path | Live | Meaning |
| --- | --- | --- |
| `/admin/creative`, `/admin/creative/obs`, `/admin/creative/usage` | yes | the Creative Production Studio is deployed |
| `/admin/veo`, `/admin/publishing`, `/admin/media`, `/admin/jobs` | yes | the earlier releases are deployed |
| `/admin/video` | **no** | the video pipeline dashboard is not deployed |
| `/admin/creative/composer` | **no** | the FFmpeg composer is not deployed |
| `/admin/social` | **no** | the social publishing UI is not deployed |

So the running image is at or after `5869bd7` and before `0eb49da`. Everything in the follow-up
pass -- the video dashboard, the composer, clip-to-draft, local clipping, the provenance and cost
fixes, the throttle, the OBS preset action -- is committed, tested and **not** running.

`/health` returns `200 {"ok":true}`.

## The other thing a deploy needs, which is not a permission

**No media worker is running.** `docker-compose.lean.yml` defines postgres, growth-api, caddy,
backup, listmonk and uptime-kuma. `media-worker` exists only in `docker-compose.worker.yml`,
which is not deployed, and FFmpeg is deliberately absent from the API image.

Until a worker runs, these queue and never execute: `media_probe`, `media_build_variant`, the Veo
store step, `creative_remux`, `localclip_run`, and the whole render stage. `/admin/video` and the
composer both report this, measured from the queue age rather than read from configuration -- so
the symptom is visible in the product rather than only in a log.
