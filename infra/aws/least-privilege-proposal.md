# Least-privilege proposal for the deploy identity and the media worker

Written, not applied. Read the warning in §3 before running anything here.

## 1. What is actually in place

`arn:aws:iam::273709947018:user/vq-deployer` holds two AWS managed policies:

| Policy | Effect |
| --- | --- |
| `arn:aws:iam::aws:policy/AdministratorAccess` | every action on every resource |
| `arn:aws:iam::aws:policy/IAMFullAccess` | create, modify and delete any IAM principal |

`.kiro/steering/aws-infra.md` says IAM stays least-privilege and that any request widening it
should be flagged. This is the widest grant AWS offers, and `IAMFullAccess` on top of
`AdministratorAccess` means the identity can also escalate or remove other principals.

The instance role, by contrast, is already correct — `infra/aws/main.tf` grants it
`ssm:GetParameter*` on `/vyomquant-growth*`, `s3:GetObject` on `releases/*` and `s3:PutObject` on
`backups/*`, and nothing else. The gap is the human/CI deploy identity, not the instance.

## 2. What the deploy identity actually needs

Taken from what the repository's scripts and the live deployment really do, rather than from what
a convenient policy would cover.

| Task | Where it happens | AWS calls |
| --- | --- | --- |
| Deploy application code | **SSH to the Lightsail host**, `git pull`, `docker compose up` | **none** |
| Set third-party secrets | `scripts/aws_set_secrets.sh` | `ssm:PutParameter` on `/vyomquant-growth*` |
| Read deploy config | `infra/aws/remote_deploy.sh` (EC2 path only) | `ssm:GetParametersByPath` |
| Verify backups | operator check | `s3:ListBucket`, `s3:GetObject` on the backup bucket |
| Inspect the fleet | audit | `lightsail:GetInstances`, `ec2:DescribeInstances`, `ssm:DescribeParameters` |

The headline is the first row: **the live deployment path makes no AWS API calls at all.** It is
SSH plus Docker. So the deploy identity needs nothing for the thing it is named after.

Veo adds no AWS IAM requirement. Vertex AI authenticates with Google Application Default
Credentials, which is a separate trust path — see `.kiro/specs/veo-ai-video-studio/design.md` §9.

## 3. Why this has not been applied

**The account is shared.** `273709947018` also holds `aerora-adp24-*`, `sagemaker-ap-south-1-*`,
`aimodeltraining`, `vyomquant-frontend` and two stopped `AERORA-ISAAC-SIM` GPU instances. Whether
`vq-deployer` is the identity used for any of that is not knowable from this repository, and
replacing `AdministratorAccess` on an identity that turns out to drive an unrelated pipeline
breaks that pipeline with an error that names a permission rather than a cause.

**Detaching the wrong policy can lock you out.** `IAMFullAccess` is what would let this identity
grant itself back whatever it removed. Detach both in one step, get the replacement policy wrong,
and the recovery path is the account root credentials.

So the change belongs to whoever knows what else uses this identity. The safe sequence is in §5:
create a *new* user, prove a real deploy works with it, and only then narrow the old one.

## 4. The proposed policy

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ManageGrowthSecrets",
      "Effect": "Allow",
      "Action": ["ssm:PutParameter", "ssm:GetParameter", "ssm:GetParameters",
                 "ssm:GetParametersByPath", "ssm:AddTagsToResource"],
      "Resource": "arn:aws:ssm:ap-south-1:273709947018:parameter/vyomquant-growth*"
    },
    {
      "Sid": "ListParameterNamesForAudit",
      "Effect": "Allow",
      "Action": ["ssm:DescribeParameters"],
      "Resource": "*"
    },
    {
      "Sid": "ReadBackupsForVerification",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::vq-growth-backups-273709947018"
    },
    {
      "Sid": "ReadBackupObjects",
      "Effect": "Allow",
      "Action": ["s3:GetObject"],
      "Resource": "arn:aws:s3:::vq-growth-backups-273709947018/*"
    },
    {
      "Sid": "InspectTheFleet",
      "Effect": "Allow",
      "Action": ["lightsail:GetInstances", "lightsail:GetInstance",
                 "lightsail:GetStaticIps", "ec2:DescribeInstances",
                 "ssm:DescribeInstanceInformation", "sts:GetCallerIdentity"],
      "Resource": "*"
    }
  ]
}
```

Deliberately **not** included, each for a reason worth stating:

- `ssm:DeleteParameter` — removing a production secret is not part of deploying one.
- `s3:DeleteObject` on the backup bucket — the whole point of the write-only instance credential
  is that losing the host cannot take the backup history with it. A deploy identity that can
  delete backups reintroduces exactly that risk.
- `iam:*` — nothing in the repository's deploy path creates or modifies a principal.
- `ec2:RunInstances`, `lightsail:CreateInstances` — provisioning is a separate, approved act, not
  something a release identity should be able to do by accident.
- Terraform's full surface. `scripts/aws_deploy.sh` would need far more than this, and that
  script should not be run at all: it targets the EC2 instance rather than the Lightsail host
  serving `growth.vyomquant.in`, `infra/aws/main.tf` declares no backend so a local `init` starts
  from empty state, and it runs `apply -auto-approve`. If the EC2 path is ever revived, give
  Terraform its own role assumed deliberately, rather than widening this user.

## 5. How to apply it safely

```bash
# 1. New identity, so the current one keeps working while this is proven.
aws iam create-user --user-name vq-release
aws iam put-user-policy --user-name vq-release \
  --policy-name vq-release-access \
  --policy-document file://infra/aws/least-privilege-proposal.policy.json

# 2. Prove it. Each of these must succeed with the new keys:
aws ssm describe-parameters --region ap-south-1 --query 'length(Parameters)'
aws s3 ls s3://vq-growth-backups-273709947018/postgres/ --region ap-south-1 | tail -3
aws lightsail get-instances --region ap-south-1 --query 'instances[].name'
bash scripts/aws_set_secrets.sh      # the only script that really needs write access

# 3. Prove a real release still works end to end, which uses no AWS call at all:
ssh -i ~/.ssh/vq-growth-key.pem ubuntu@16.4.71.123 'cd /srv/vq/app && git status'

# 4. Only now narrow the old identity. Keep IAMFullAccess until last, so there is a way back.
aws iam detach-user-policy --user-name vq-deployer \
  --policy-arn arn:aws:iam::aws:policy/AdministratorAccess
# verify everything above still works, then:
aws iam detach-user-policy --user-name vq-deployer \
  --policy-arn arn:aws:iam::aws:policy/IAMFullAccess
```

Rotate the old access keys after step 4; detaching a policy does not invalidate keys.

## 6. The media worker's AWS access

The worker added by `docker-compose.worker.yml` needs S3 for the media library and nothing else.
It should get its own credential rather than reusing the instance's write-only backup user, which
cannot read and so cannot serve `/admin/media`.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "MediaObjects",
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::<MEDIA_S3_BUCKET>/<MEDIA_S3_PREFIX>/*"
    },
    {
      "Sid": "MediaListing",
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<MEDIA_S3_BUCKET>",
      "Condition": {"StringLike": {"s3:prefix": ["<MEDIA_S3_PREFIX>/*"]}}
    }
  ]
}
```

`s3:DeleteObject` is included because `storage.delete()` is called from cleanup paths after a
failed render. It is scoped to the media prefix, so it cannot reach `backups/` even if the two
ever share a bucket — which they should not.

## 7. Google Cloud, for comparison

Not AWS IAM, but the same principle and the same place to record it. The Veo worker needs:

- `roles/aiplatform.user` on the project — submit and poll generation operations.
- `roles/storage.objectViewer` on the output bucket **only if** `VEO_OUTPUT_GCS_URI` is set.
  Leave it unset and Veo returns bytes inline, which needs no bucket and no grant at all.

Prefer Workload Identity Federation from the worker's AWS role over a downloaded service-account
key: there is then no file to leak, and nothing to rotate. A key file, if used, is mounted
read-only and never committed — `growth_api/app/veo.py` reads no credential variable of any kind,
so there is no value for it to leak.
