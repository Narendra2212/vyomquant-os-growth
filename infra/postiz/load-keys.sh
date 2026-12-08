#!/bin/bash
# Write keys.env from SSM Parameter Store /vyomquant/postiz/<ENV_NAME> (SecureString), e.g.
# /vyomquant/postiz/LINKEDIN_CLIENT_ID. Values never pass through a terminal or a log.
set -euo pipefail
cd "$(dirname "$0")"
TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
REGION=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/region)
umask 077
aws ssm get-parameters-by-path --region "$REGION" --path /vyomquant/postiz/ --with-decryption \
  --query 'Parameters[].[Name,Value]' --output text \
  | awk -F'\t' '{n=$1; sub(".*/","",n); if (n ~ /^[A-Z0-9_]+$/) printf "%s=%s\n", n, $2}' > keys.env.new
mv keys.env.new keys.env
echo "keys.env: $(wc -l < keys.env) key(s) loaded"
