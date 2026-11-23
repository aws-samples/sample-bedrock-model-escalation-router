#!/usr/bin/env bash
#
# Tear down the hosted UI stack (CloudFront, Lambda@Edge, ALB, Fargate, VPC, and the Cognito
# user pool IF this stack created it). A REUSED user pool is never deleted — only the app
# client and group this stack added are removed. The AgentCore Runtime is not touched.
#
# Note: Lambda@Edge replicas take a while to clear after CloudFront is deleted. If the delete
# fails on the Lambda@Edge functions, wait ~1 hour and run this script again.
#
# Usage: scripts/destroy_ui.sh [region]

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INFRA="$ROOT/ui-infra"
STACK="${UI_STACK_NAME:-RouterHostedUi}"
REGION="${1:-${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}}"
REGION="${REGION:-us-west-2}"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"

aws cloudformation describe-stacks --stack-name "$STACK" >/dev/null 2>&1 \
  || { echo "Stack $STACK not found in $REGION — nothing to delete."; exit 0; }
REUSED=$(aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='ReusedUserPool'].OutputValue" --output text)
POOL=$(aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'].OutputValue" --output text)

echo "This deletes stack '$STACK' in $ACCOUNT/$REGION."
if [ "$REUSED" = "true" ]; then
  echo "  The reused user pool $POOL is kept (only our app client/group are removed)."
else
  echo "  The user pool $POOL WAS CREATED BY THIS STACK and will be DELETED, including all its users."
fi
read -r -p "  Type the stack name to confirm: " confirm
[ "$confirm" = "$STACK" ] || { echo "Aborted."; exit 1; }

aws cloudformation delete-stack --stack-name "$STACK"
echo "  Deleting… (CloudFront + Lambda@Edge removal can take 10-20 minutes)"
if aws cloudformation wait stack-delete-complete --stack-name "$STACK"; then
  rm -f "$INFRA/outputs.json"
  echo "Done — stack $STACK deleted."
else
  echo "Delete did not finish cleanly. If it failed on the Lambda@Edge functions, wait ~1 hour"
  echo "for CloudFront to release the replicas, then run this script again."
  exit 1
fi
