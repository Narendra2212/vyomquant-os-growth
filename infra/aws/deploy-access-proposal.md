# The one permission still blocking a deploy

`infra/aws/least-privilege-proposal.policy.json` covers Parameter Store, the backup bucket and
`ssm:DescribeInstanceInformation`.

**Only the fleet-inspection half of that is actually attached.** Re-probed 2026-12-04:

```
$ aws ssm describe-instance-information --region ap-south-1
i-0e56f710bca007605   Online                              # works

$ aws ssm get-parameters-by-path --path /vyomquant-growth --region ap-south-1
AccessDeniedException: ... is not authorized to perform: ssm:GetParametersByPath
```

So the `InspectTheFleet` statement is live and `ManageGrowthSecrets` is not. That matters in one
direction only, and it is worth being precise about which:

- It does **not** block a deploy. `remote_deploy.sh` reads Parameter Store *from the instance*,
  using the instance's own IAM role, so the `github-actions` user never needs to read it.
- It **does** block getting a new secret *in*. `scripts/aws_set_secrets.sh` and
  `Set-GrowthSecrets.ps1` call `ssm:PutParameter` as `github-actions`, so until
  `ManageGrowthSecrets` is attached there is no way to put `XAI_API_KEY` or `TELEGRAM_BOT_TOKEN`
  into Parameter Store -- and a deploy would then bring up a stack whose `.env` is still seeded
  from `.env.example`, with every connector false and no model key.

Attach `least-privilege-proposal.policy.json` as well as whichever option below you choose.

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

The document and its policy are now real files rather than a sketch:

| File | What to do with it |
| --- | --- |
| `infra/aws/VyomQuantGrowthDeploy.ssm.yaml` | `aws ssm create-document --name VyomQuantGrowthDeploy --document-type Command --document-format YAML --content file://...` |
| `infra/aws/deploy-document.policy.json` | attach to `github-actions`, alongside `least-privilege-proposal.policy.json` |

Register the document **before** attaching the policy. Granting `SendCommand` on a document that
does not exist yet means the first deploy fails with `InvalidDocument` rather than
`AccessDenied`, which is a confusing way to learn the order matters.

`allowedPattern` on every parameter is the part that matters: without it a parameter is a shell
injection point and the document is Option A wearing a hat. All four are pattern-constrained and
tested -- `releases/2026-12-04-b4f934a.zip` is accepted, `x.zip; rm -rf /`, `../../etc/passwd.zip`
and `ap-south-1 && curl evil` are rejected.

### The YAML previously sketched here did not run

It was written from the shape of the deploy rather than from the scripts. Recorded because the
corrections are the interesting part, and because a reader who finds this section in an old
revision should know not to register it:

| Sketched | Actually |
| --- | --- |
| `cd /srv/vq/app` | the app is at `/opt/vq/app` (`remote_deploy.sh:6`). `/srv/vq` is the *media* root |
| `git fetch` / `git checkout <gitRef>` | releases are S3 zips, not git refs (`Deploy-GrowthOS.ps1:414-417`). The host may hold no clone at all |
| `bash infra/aws/remote_deploy.sh` | the script is `remote_deploy.sh <region> <ssm_path> <bucket> <release_key>` under `set -euo pipefail`, so an argument-less call dies on `REGION="$1"` before doing anything |
| `sudo -u postgres pg_dump` | PostgreSQL runs in a container. There is no postgres user or `pg_dump` binary on the host |
| `pg_dump -Fc growth` | the growth database alone is not a backup. `scripts/pg-backup.sh` says why: listmonk holds the subscribers, n8n holds the workflows **and their encrypted credentials**, and roles need a separate dump or nothing reloads onto a fresh cluster |

The last one is the one that would have hurt. A pre-deploy backup that silently omits n8n's
encrypted credentials is worse than no backup, because it looks like one. The document now calls
`scripts/pg-backup.sh` -- the script the nightly `backup` service already uses -- as its own first
step, and fails the invocation if the dump is missing or zero-length, which is what requirements
12.4 and 10.3 are asking for.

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

Re-probed 2026-12-04 against `https://growth.vyomquant.in`, unchanged from the first probe:

| Path | Live | Meaning |
| --- | --- | --- |
| `/admin/creative`, `/admin/veo`, `/admin/publishing`, `/admin/studio` | 303 | the earlier releases are deployed |
| `/admin/video` | **404** | the video pipeline dashboard is not deployed |
| `/admin/creative/composer` | **404** | the FFmpeg composer is not deployed |
| `/admin/social`, `/admin/social/compose` | **404** | the whole social publishing UI is not deployed |

`/health` returns `200`.

So the running image is still at or after `5869bd7` and before `0eb49da`, and the gap has grown
rather than closed. Everything in the follow-up pass is committed, tested and **not** running --
the video dashboard, the composer, clip-to-draft, local clipping, the provenance and cost fixes,
the throttle, the OBS preset action -- and so is everything after it:

- the move to xAI Grok (`00fc6b0`), so production still has no working model key at all
- the `*_PUBLISH_ENABLED` keys in the secret scripts (`d33bd1d`)
- the unified social publishing work, which is why all four `/admin/social` paths 404

A deploy is therefore not a routine catch-up. It moves production across the model-provider swap
and the social publishing schema in one step, which is exactly why the backup in the document
above is a gate rather than a courtesy.

## The other thing a deploy needs, which is not a permission

**No media worker is running.** `docker-compose.lean.yml` defines postgres, growth-api, caddy,
backup, listmonk and uptime-kuma. `media-worker` exists only in `docker-compose.worker.yml`,
which is not deployed, and FFmpeg is deliberately absent from the API image.

Until a worker runs, these queue and never execute: `media_probe`, `media_build_variant`, the Veo
store step, `creative_remux`, `localclip_run`, and the whole render stage. `/admin/video` and the
composer both report this, measured from the queue age rather than read from configuration -- so
the symptom is visible in the product rather than only in a log.
