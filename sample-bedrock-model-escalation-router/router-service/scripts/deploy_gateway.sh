#!/usr/bin/env bash
#
# Optional: the router as a standard model endpoint (E16) — OpenAI-compatible clients and SDKs call
# it with a base URL, a user's access token, and model "router". AgentCore Gateway (JWT) in front of
# the deployed router; the hosted UI and its path are unchanged.
#
# Prerequisites: the router (scripts/deploy_agentcore.sh — it allows the identity header the gateway
# sets) and the hosted UI (scripts/deploy_ui.sh — its Cognito user pool and access group are reused:
# same users, same group rule).
#
# Usage:
#   scripts/deploy_gateway.sh [region] [--yes]          create or update
#   scripts/deploy_gateway.sh status [region]
#   scripts/deploy_gateway.sh destroy [region] [--yes]  delete only what this script created
#
# The ids it creates are recorded in gateway/.deployed.json (local, not committed); `destroy` (and
# scripts/destroy_all.sh) delete only those, after checking each one — never a lookup by name.
#
# Optional overrides:
#   GATEWAY_NAME (router-gw)            name prefix for everything this script creates
#   COGNITO_USER_POOL_ID / COGNITO_REQUIRED_GROUP   default: from ui-infra/outputs.json
#   AGENT_RUNTIME_ARN                   default: from agent/.bedrock_agentcore.yaml
#   API_TOKEN_CALLBACK_PORT (8976)      localhost port for scripts/get_api_token.py sign-in
#   API_REFRESH_TOKEN_HOURS (12)        refresh-token lifetime of the API app client
#   GATEWAY_ID                          destroy: a gateway to remove when no record exists
#   KEEP_LOGS=1                         destroy: keep the interceptor's log group

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="$ROOT/.venv"
CMD="up"; ASSUME_YES=0; REGION_ARG=""
for a in "$@"; do
  case "$a" in
    -y|--yes) ASSUME_YES=1;;
    status|destroy) CMD="$a";;
    *) REGION_ARG="$a";;
  esac
done
[ "$CMD" = destroy ] && PYCMD=down || PYCMD="$CMD"

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
info() { printf '  %s\n' "$1"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$1" >&2; exit 1; }

bold "==> Preflight"
command -v aws >/dev/null || die "AWS CLI not found."
[ -x "$VENV/bin/python" ] || die "No venv at $VENV — run scripts/deploy_agentcore.sh first."
CALLER=$(aws sts get-caller-identity --output text --query 'join(`|`,[Account,Arn])' 2>/dev/null) \
  || die "AWS credentials not configured/expired."
ACCOUNT="${CALLER%%|*}"
REGION="${REGION_ARG:-${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}}"
REGION="${REGION:-us-west-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
info "Account: $ACCOUNT   Region: $REGION   Identity: ${CALLER#*|}"

OUTPUTS="$ROOT/ui-infra/outputs.json"
read_output() { [ -f "$OUTPUTS" ] && "$VENV/bin/python" -c \
  "import json,sys; print(next(iter(json.load(open(sys.argv[1])).values())).get(sys.argv[2],''))" "$OUTPUTS" "$1" || true; }
export COGNITO_USER_POOL_ID="${COGNITO_USER_POOL_ID:-$(read_output UserPoolId)}"
export COGNITO_REQUIRED_GROUP="${COGNITO_REQUIRED_GROUP-$(read_output AccessGroupName)}"
[ -n "$COGNITO_USER_POOL_ID" ] || [ "$CMD" = destroy ] \
  || die "No Cognito user pool: deploy the hosted UI first, or set COGNITO_USER_POOL_ID."

YAML="$ROOT/agent/.bedrock_agentcore.yaml"
export AGENT_RUNTIME_ARN="${AGENT_RUNTIME_ARN:-$( [ -f "$YAML" ] && grep -oE \
  'arn:aws:bedrock-agentcore:[a-z0-9-]+:[0-9]+:runtime/[A-Za-z0-9_-]+' "$YAML" | head -1 || true)}"
[ -n "$AGENT_RUNTIME_ARN" ] || [ "$CMD" = destroy ] \
  || die "No router Runtime ARN: deploy the router first, or set AGENT_RUNTIME_ARN."
if [ "$CMD" = destroy ]; then
  bold "==> Plan (recorded resources, verified; nothing deleted yet)"
  "$VENV/bin/python" "$ROOT/scripts/gateway_setup.py" plan
else
  info "Router:     $AGENT_RUNTIME_ARN"
  info "User pool:  $COGNITO_USER_POOL_ID   access group: ${COGNITO_REQUIRED_GROUP:-<none: any user in the pool>}"
fi

if [ "$CMD" != status ] && [ "$ASSUME_YES" != 1 ]; then
  if [ "$CMD" = destroy ]; then
    q="Delete the resources listed above? (router, UI, pool and users are kept)"
  else
    q="Create/update gateway '${GATEWAY_NAME:-router-gw}' (internet-reachable, JWT sign-in required) in $ACCOUNT / $REGION?"
  fi
  read -r -p "  $q [y/N] " ok
  case "$ok" in y|Y|yes|YES) ;; *) die "Aborted." ;; esac
fi

"$VENV/bin/python" "$ROOT/scripts/gateway_setup.py" "$PYCMD"
