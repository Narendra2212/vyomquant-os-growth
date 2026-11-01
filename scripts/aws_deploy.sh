#!/usr/bin/env bash
# Build + upload a release with Terraform, then deploy it to the instance via SSM Run Command (no SSH).
# Usage: scripts/aws_deploy.sh [--import-workflows]
set -euo pipefail
cd "$(dirname "$0")/../infra/aws"
terraform init -input=false >/dev/null
terraform apply -input=false -auto-approve
REGION=$(terraform output -raw region 2>/dev/null || grep -E '^region' terraform.tfvars | cut -d'"' -f2)
IID=$(terraform output -raw instance_id); BUCKET=$(terraform output -raw bucket)
KEY=$(terraform output -raw release_key); SSM_PATH=$(terraform output -raw ssm_path)
echo "Waiting for the instance to be reachable through SSM..."
for i in $(seq 1 60); do
  [ "$(aws ssm describe-instance-information --region "$REGION" --filters Key=InstanceIds,Values="$IID" \
       --query 'InstanceInformationList[0].PingStatus' --output text 2>/dev/null)" = "Online" ] && break
  sleep 10
done
CMD="test -x /opt/vq/remote_deploy.sh || { echo 'first boot still running: tail /var/log/vq-bootstrap.log'; exit 1; }; \
aws s3 cp s3://$BUCKET/$KEY /tmp/r.zip --region $REGION --only-show-errors && rm -rf /tmp/r && unzip -q /tmp/r.zip -d /tmp/r && \
install -m 755 \$(find /tmp/r -name remote_deploy.sh | head -1) /opt/vq/remote_deploy.sh && \
PATH=\$PATH:/snap/bin /opt/vq/remote_deploy.sh $REGION $SSM_PATH $BUCKET $KEY ${1:-}"
CID=$(aws ssm send-command --region "$REGION" --instance-ids "$IID" --document-name AWS-RunShellScript \
      --timeout-seconds 1800 --parameters "commands=[\"$CMD\"]" --query 'Command.CommandId' --output text)
echo "Deploying (command $CID)..."
for i in $(seq 1 180); do
  ST=$(aws ssm get-command-invocation --region "$REGION" --command-id "$CID" --instance-id "$IID" \
       --query Status --output text 2>/dev/null || echo Pending)
  case "$ST" in Success|Failed|Cancelled|TimedOut) break;; esac
  sleep 10
done
echo "Status: $ST"
aws ssm get-command-invocation --region "$REGION" --command-id "$CID" --instance-id "$IID" \
  --query '[Status,StandardOutputContent,StandardErrorContent]' --output text | tail -40
terraform output urls
terraform output dns_records_needed
