#!/usr/bin/env bash
# SUPERSEDED. This set up the first version of the deploy workflow, which targeted the EC2
# instance i-0e56f710bca007605 with stored access keys. growth.vyomquant.in is served by the
# Lightsail instance vq-growth-2gb, and the workflow now deploys there with GitHub OIDC and no
# keys; see infra/aws/github-deploy.md. Kept for reference only; you do not need to run it.
#
# One-time AWS setup for the GitHub deploy workflow (.github/workflows/deploy.yml).
#
# Run it as an AWS administrator. The easiest place is AWS CloudShell (console, top bar, region
# Mumbai/ap-south-1), which is already signed in and has the AWS CLI:
#
#   git clone https://github.com/Narendra2212/vyomquant-os-growth && cd vyomquant-os-growth
#   bash scripts/aws_github_deploy_setup.sh            # add --new-key to mint a fresh access key
#
# It is safe to run again. What it does:
#   1. registers (or updates) the VyomQuantGrowthDeploy SSM document
#   2. finds the release bucket
#   3. gives the github-actions IAM user exactly: run that document on the growth instance,
#      read back the result, upload to releases/, manage /vyomquant-growth parameters
#   4. creates SOCIAL_SECRET_KEY in Parameter Store if it does not exist (never overwrites it:
#      a new key would make every stored credential unreadable)
#   5. with --new-key, creates an access key for github-actions and prints it ONCE
# Then it prints exactly what to paste into GitHub.
set -euo pipefail
REGION=${AWS_REGION:-ap-south-1}
INSTANCE=${DEPLOY_INSTANCE_ID:-i-0e56f710bca007605}
USER_NAME=${DEPLOY_IAM_USER:-github-actions}
DOC=VyomQuantGrowthDeploy
SSM_PATH=/vyomquant-growth
ROOT=$(cd "$(dirname "$0")/.." && pwd)
NEW_KEY=0; [ "${1:-}" = "--new-key" ] && NEW_KEY=1
export AWS_DEFAULT_REGION=$REGION

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
echo "account $ACCOUNT, region $REGION, instance $INSTANCE"

echo "== 1. deploy document"
if aws ssm describe-document --name "$DOC" >/dev/null 2>&1; then
  VER=$(aws ssm update-document --name "$DOC" --document-format YAML \
          --content "file://$ROOT/infra/aws/$DOC.ssm.yaml" --document-version '$LATEST' \
          --query DocumentDescription.DocumentVersion --output text 2>/dev/null || true)
  if [ -n "$VER" ]; then
    aws ssm update-document-default-version --name "$DOC" --document-version "$VER" >/dev/null
    echo "updated to version $VER"
  else
    echo "already up to date"
  fi
else
  aws ssm create-document --name "$DOC" --document-type Command --document-format YAML \
    --content "file://$ROOT/infra/aws/$DOC.ssm.yaml" >/dev/null
  echo "registered"
fi

echo "== 2. release bucket"
BUCKET=${DEPLOY_BUCKET:-}
if [ -z "$BUCKET" ]; then
  for b in $(aws s3api list-buckets --query "Buckets[?starts_with(Name, 'vyomquant-growth')].Name" --output text); do
    if aws s3api list-objects-v2 --bucket "$b" --prefix releases/ --max-keys 1 \
         --query 'KeyCount' --output text 2>/dev/null | grep -qv '^0$'; then BUCKET=$b; break; fi
  done
fi
[ -n "$BUCKET" ] || { echo "No vyomquant-growth-* bucket with releases/ found. Re-run with DEPLOY_BUCKET=<name>."; exit 1; }
echo "bucket $BUCKET"

echo "== 3. permissions for IAM user $USER_NAME"
aws iam get-user --user-name "$USER_NAME" >/dev/null 2>&1 || aws iam create-user --user-name "$USER_NAME" >/dev/null
# ONE customer-managed policy, attached through a GROUP. Two AWS limits shaped this:
#   * inline policies on a user share a 2,048-byte budget, which these statements exceed;
#   * a user can have at most 10 managed policies attached, and github-actions already has 10.
# A group has its own 10-policy allowance, so the user's existing attachments are untouched.
POLICY=growth-github-deploy
GROUP=growth-deployers
ARN="arn:aws:iam::$ACCOUNT:policy/$POLICY"
DOCJSON=$(ACCOUNT="$ACCOUNT" INSTANCE="$INSTANCE" BUCKET="$BUCKET" DIR="$ROOT/infra/aws" python3 - <<'PY'
import json, os
d = os.environ["DIR"]
statements = []
for name in ("least-privilege-proposal", "deploy-document", "release-upload"):
    text = open(f"{d}/{name}.policy.json").read()
    text = (text.replace("273709947018", os.environ["ACCOUNT"])
                .replace("i-0e56f710bca007605", os.environ["INSTANCE"])
                .replace("REPLACE_WITH_DEPLOY_BUCKET", os.environ["BUCKET"]))
    statements += json.loads(text)["Statement"]
print(json.dumps({"Version": "2012-10-17", "Statement": statements}, separators=(",", ":")))
PY
)
if aws iam get-policy --policy-arn "$ARN" >/dev/null 2>&1; then
  # A managed policy keeps at most five versions: drop the oldest non-default one first.
  N=$(aws iam list-policy-versions --policy-arn "$ARN" --query 'length(Versions)' --output text)
  if [ "$N" -ge 5 ]; then
    OLD=$(aws iam list-policy-versions --policy-arn "$ARN" \
            --query 'Versions[?!IsDefaultVersion].VersionId' --output text | awk '{print $NF}')
    aws iam delete-policy-version --policy-arn "$ARN" --version-id "$OLD"
  fi
  aws iam create-policy-version --policy-arn "$ARN" --policy-document "$DOCJSON" \
    --set-as-default >/dev/null
  echo "policy $POLICY updated"
else
  aws iam create-policy --policy-name "$POLICY" --policy-document "$DOCJSON" >/dev/null
  echo "policy $POLICY created"
fi
aws iam get-group --group-name "$GROUP" >/dev/null 2>&1 || aws iam create-group --group-name "$GROUP" >/dev/null
aws iam attach-group-policy --group-name "$GROUP" --policy-arn "$ARN"
aws iam add-user-to-group --group-name "$GROUP" --user-name "$USER_NAME"
echo "$USER_NAME is in $GROUP, which has $POLICY"
# Leftovers from an earlier version of this script, which made three separate policies.
for leftover in growth-least-privilege growth-deploy-document growth-release-upload; do
  L="arn:aws:iam::$ACCOUNT:policy/$leftover"
  aws iam get-policy --policy-arn "$L" >/dev/null 2>&1 || continue
  aws iam detach-user-policy --user-name "$USER_NAME" --policy-arn "$L" 2>/dev/null || true
  for v in $(aws iam list-policy-versions --policy-arn "$L" \
               --query 'Versions[?!IsDefaultVersion].VersionId' --output text); do
    aws iam delete-policy-version --policy-arn "$L" --version-id "$v"
  done
  aws iam delete-policy --policy-arn "$L" && echo "removed leftover $leftover"
done

echo "== 4. SOCIAL_SECRET_KEY"
if aws ssm get-parameter --name "$SSM_PATH/SOCIAL_SECRET_KEY" >/dev/null 2>&1; then
  echo "already present, left unchanged"
else
  KEY=$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')
  aws ssm put-parameter --name "$SSM_PATH/SOCIAL_SECRET_KEY" --type SecureString --value "$KEY" >/dev/null
  unset KEY
  echo "created (SecureString; never printed)"
fi

echo "== 5. access key"
if [ "$NEW_KEY" = 1 ]; then
  N=$(aws iam list-access-keys --user-name "$USER_NAME" --query 'length(AccessKeyMetadata)' --output text)
  if [ "$N" -ge 2 ]; then
    echo "$USER_NAME already has 2 keys. Delete the unused one first:"
    aws iam list-access-keys --user-name "$USER_NAME" --output table
    exit 1
  fi
  aws iam create-access-key --user-name "$USER_NAME" \
    --query 'AccessKey.[AccessKeyId,SecretAccessKey]' --output text |
    while read -r id secret; do
      echo "AWS_ACCESS_KEY_ID     = $id"
      echo "AWS_SECRET_ACCESS_KEY = $secret"
      echo "(shown once: paste both into GitHub now)"
    done
else
  echo "skipped (re-run with --new-key if the GitHub secrets are not set yet)"
fi

cat <<MSG

== Now in GitHub: Settings -> Secrets and variables -> Actions
   Secrets:   AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY   (from step 5)
   Variables: DEPLOY_BUCKET = $BUCKET
Then: Actions -> deploy -> Run workflow.
MSG
