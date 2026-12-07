#!/usr/bin/env bash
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
# Customer-managed policies, not inline ones: inline policies on a user share a 2,048-byte
# budget, which these three exceed together. Each managed policy may be 6,144 bytes.
put() {  # name file [sed expression]
  local doc arn
  doc=$(sed -e "${3:-s/^//}" "$ROOT/infra/aws/$2" | python3 -c 'import json,sys;print(json.dumps(json.load(sys.stdin),separators=(",",":")))')
  arn="arn:aws:iam::$ACCOUNT:policy/$1"
  if aws iam get-policy --policy-arn "$arn" >/dev/null 2>&1; then
    # Keep at most five versions: drop the oldest non-default one before adding a new one.
    old=$(aws iam list-policy-versions --policy-arn "$arn" \
            --query 'Versions[?!IsDefaultVersion].VersionId' --output text | awk '{print $NF}')
    n=$(aws iam list-policy-versions --policy-arn "$arn" --query 'length(Versions)' --output text)
    [ "$n" -ge 5 ] && [ -n "$old" ] && aws iam delete-policy-version --policy-arn "$arn" --version-id "$old"
    aws iam create-policy-version --policy-arn "$arn" --policy-document "$doc" --set-as-default >/dev/null
  else
    aws iam create-policy --policy-name "$1" --policy-document "$doc" >/dev/null
  fi
  aws iam attach-user-policy --user-name "$USER_NAME" --policy-arn "$arn"
  echo "attached $1"
}
put growth-least-privilege least-privilege-proposal.policy.json
put growth-deploy-document deploy-document.policy.json "s/273709947018/$ACCOUNT/g; s/i-0e56f710bca007605/$INSTANCE/g"
put growth-release-upload release-upload.policy.json "s/REPLACE_WITH_DEPLOY_BUCKET/$BUCKET/"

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
