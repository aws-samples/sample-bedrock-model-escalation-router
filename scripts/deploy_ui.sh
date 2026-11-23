#!/usr/bin/env bash
#
# Deploy the HOSTED test UI for the AgentCore Model Escalation Router:
#
#   User ─HTTPS─▶ CloudFront ── Lambda@Edge Cognito sign-in (aws-samples/cloudfront-authorization-at-edge)
#              ─▶ internal ALB (VPC origin, private subnets) ─▶ ECS Fargate (Streamlit) ─▶ AgentCore Runtime
#
# Steps (each checked, re-runnable):
#   1. Preflight   — AWS CLI, credentials, Node/npm, Docker running, region, Runtime ARN.
#   2. Cognito     — create a new user pool, or reuse an existing one (adds an app client + group only).
#   3. Deploy      — CDK stack (bootstraps CDK in the region if needed).
#   4. Users       — invite admin-created user(s) and add them to the access group.
#   5. Verify gate — an anonymous request must be redirected to Cognito sign-in (never served).
#
# Usage:
#   scripts/deploy_ui.sh [region]          # interactive
#   ADMIN_EMAIL=a@example.com scripts/deploy_ui.sh us-west-2 --yes    # non-interactive
#
# Optional env (non-interactive / CI):
#   AGENT_RUNTIME_ARN     Runtime to call (default: resolved from agent/.bedrock_agentcore.yaml)
#   EXISTING_USER_POOL_ID Reuse this Cognito user pool (default: create a new one)
#   ADMIN_EMAIL           Comma-separated user email(s) to invite
#   ACCESS_GROUP          Cognito group allowed in (default: router-users)
#   MFA                   New pools only: optional | required | off  (default: optional)
#   COGNITO_DOMAIN_PREFIX New pools only: hosted sign-in domain prefix (default: router-ui-<account>)
#   WEB_ACL_ARN           Optional AWS WAF web ACL (CLOUDFRONT scope) to attach
#   UI_STACK_NAME         CloudFormation stack name (default: RouterHostedUi)
#
# Teardown: scripts/destroy_ui.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INFRA="$ROOT/ui-infra"
OUTPUTS="$INFRA/outputs.json"
STACK="${UI_STACK_NAME:-RouterHostedUi}"

ASSUME_YES=0; REGION_ARG=""
for a in "$@"; do case "$a" in -y|--yes) ASSUME_YES=1 ;; *) REGION_ARG="$a" ;; esac; done

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
info() { printf '  %s\n' "$1"; }
warn() { printf '  \033[33m%s\033[0m\n' "$1"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$1" >&2; exit 1; }
ask()  { # ask <prompt> <default>  → echoes the answer (default when --yes)
  local reply
  if [ "$ASSUME_YES" = 1 ]; then echo "$2"; return; fi
  read -r -p "  $1 " reply
  echo "${reply:-$2}"
}
yes_no() { case "$1" in y|Y|yes|YES) return 0 ;; *) return 1 ;; esac; }

# --- 1. Preflight ------------------------------------------------------------
bold "==> 1/5 Preflight"
for t in aws node npm docker; do command -v "$t" >/dev/null 2>&1 || die "'$t' is required but not on PATH."; done
docker info >/dev/null 2>&1 || die "Docker is installed but not running. Start Docker Desktop (it builds the UI image) and re-run."

CALLER=$(aws sts get-caller-identity --output text --query 'join(`|`,[Account,Arn])' 2>/dev/null) \
  || die "AWS credentials not configured/expired. Log in (e.g. 'aws sso login') and re-run."
ACCOUNT="${CALLER%%|*}"
REGION="${REGION_ARG:-${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}}"
REGION="${REGION:-us-west-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" CDK_DEFAULT_REGION="$REGION" CDK_DEFAULT_ACCOUNT="$ACCOUNT"
info "Account: $ACCOUNT   Region: $REGION   Stack: $STACK"

RUNTIME_ARN="${AGENT_RUNTIME_ARN:-}"
if [ -z "$RUNTIME_ARN" ] && [ -f "$ROOT/agent/.bedrock_agentcore.yaml" ]; then
  RT_ID=$(grep -m1 -oE 'agent_id: [A-Za-z0-9_-]+' "$ROOT/agent/.bedrock_agentcore.yaml" | awk '{print $2}' || true)
  [ -n "$RT_ID" ] && RUNTIME_ARN=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RT_ID" \
      --query agentRuntimeArn --output text 2>/dev/null || true)
fi
[ -n "$RUNTIME_ARN" ] && [ "$RUNTIME_ARN" != "None" ] \
  || die "No AgentCore Runtime found. Deploy it first (scripts/deploy_agentcore.sh) or set AGENT_RUNTIME_ARN."
case "$RUNTIME_ARN" in arn:aws*:bedrock-agentcore:"$REGION":*) ;; *) die "Runtime ($RUNTIME_ARN) is not in region $REGION." ;; esac
info "Runtime: ${RUNTIME_ARN##*/}"

# --- 2. Cognito ---------------------------------------------------------------
bold "==> 2/5 Cognito"
POOL_ID="${EXISTING_USER_POOL_ID:-}"
if [ -z "$POOL_ID" ] && [ "$ASSUME_YES" != 1 ]; then
  yes_no "$(ask "Use an EXISTING Cognito user pool? [y/N]" n)" && POOL_ID=$(ask "Existing user pool ID (e.g. ${REGION}_AbC123):" "")
fi
GROUP="${ACCESS_GROUP:-router-users}"
CTX=(-c "runtimeArn=$RUNTIME_ARN" -c "stackName=$STACK" -c "groupName=$GROUP")

if [ -n "$POOL_ID" ]; then
  # Reuse: validate, detect its domain + federated IdPs + whether the group exists. We only ADD
  # an app client (and the group if missing); the pool's own settings are never changed.
  POOL_JSON=$(aws cognito-idp describe-user-pool --user-pool-id "$POOL_ID" --output json 2>/dev/null) \
    || die "User pool '$POOL_ID' not found in $REGION (or no permission)."
  DOMAIN=$(printf '%s' "$POOL_JSON" | python3 -c 'import json,sys;p=json.load(sys.stdin)["UserPool"];print(p.get("CustomDomain") or p.get("Domain") or "")')
  IDPS=$(aws cognito-idp list-identity-providers --user-pool-id "$POOL_ID" --query 'Providers[].ProviderName' --output text 2>/dev/null | tr '\t' ',' || true)
  IDPS="COGNITO${IDPS:+,$IDPS}"
  info "Reusing pool $POOL_ID (identity providers: $IDPS)"
  # A domain/group this stack created on an earlier deploy must stay in the template — if it
  # were treated as pre-existing, CloudFormation would delete it. Only resources that pre-date
  # the stack count as the pool's own.
  OWNED=$(aws cloudformation describe-stack-resources --stack-name "$STACK" \
    --query 'StackResources[].ResourceType' --output text 2>/dev/null || true)
  OWNS_DOMAIN=0; OWNS_GROUP=0
  case "$OWNED" in *AWS::Cognito::UserPoolDomain*) OWNS_DOMAIN=1;; esac
  case "$OWNED" in *AWS::Cognito::UserPoolGroup*) OWNS_GROUP=1;; esac
  if [ "$OWNS_DOMAIN" = 1 ]; then
    info "Hosted sign-in domain: $DOMAIN (managed by this stack — keeping it)"
  elif [ -n "$DOMAIN" ]; then
    info "Hosted sign-in domain: $DOMAIN"
    CTX+=(-c "existingAuthDomain=$DOMAIN")
  else
    warn "This pool has no hosted sign-in domain; one is required."
    yes_no "$(ask "Create domain prefix 'router-ui-$ACCOUNT' on this pool? [y/N]" y)" || die "Aborted (pool unchanged)."
  fi
  if [ "$OWNS_GROUP" = 1 ]; then
    info "Access group '$GROUP' is managed by this stack — keeping it."; CTX+=(-c "createGroup=true")
  elif aws cognito-idp get-group --user-pool-id "$POOL_ID" --group-name "$GROUP" >/dev/null 2>&1; then
    info "Access group '$GROUP' exists — reusing it."; CTX+=(-c "createGroup=false")
  else
    info "Access group '$GROUP' will be created."; CTX+=(-c "createGroup=true")
  fi
  CTX+=(-c "existingUserPoolId=$POOL_ID" -c "identityProviders=$IDPS")
else
  info "A new user pool will be created (admin-created users only, no self sign-up)."
  MFA_MODE="${MFA:-}"
  [ -z "$MFA_MODE" ] && { yes_no "$(ask "Require MFA (authenticator app) for every user? [y/N]" n)" && MFA_MODE=required || MFA_MODE=optional; }
  CTX+=(-c "mfa=$MFA_MODE" -c "createGroup=true")
  [ -n "${COGNITO_DOMAIN_PREFIX:-}" ] && CTX+=(-c "domainPrefix=$COGNITO_DOMAIN_PREFIX")
fi
[ -n "${WEB_ACL_ARN:-}" ] && CTX+=(-c "webAclArn=$WEB_ACL_ARN")

EMAILS="${ADMIN_EMAIL:-}"
[ -z "$EMAILS" ] && EMAILS=$(ask "Email of the first user to invite (comma-separate several; blank to skip):" "")

echo
info "Plan: CloudFront + Cognito sign-in → internal ALB → Fargate UI → ${RUNTIME_ARN##*/}"
info "      access limited to Cognito group '$GROUP'${EMAILS:+; inviting: $EMAILS}"
info "      creates: VPC (1 NAT gateway), ECS Fargate service, internal ALB, CloudFront, Lambda@Edge (us-east-1)"
yes_no "$(ask "Proceed? [y/N]" y)" || die "Aborted (nothing deployed)."

# --- 3. Deploy ----------------------------------------------------------------
bold "==> 3/5 Deploy (CDK)"
# Invitation emails of a pool created by this stack include the UI address. It is only known after
# the first deploy (it is the CloudFront distribution), so take it from the existing stack if any.
PREV_URL=$(aws cloudformation describe-stacks --stack-name "$STACK" \
  --query "Stacks[0].Outputs[?OutputKey=='UiUrl'].OutputValue | [0]" --output text 2>/dev/null || true)
case "$PREV_URL" in https://*) CTX+=(-c "uiUrl=$PREV_URL") ;; esac
( cd "$INFRA" && npm install --no-fund --no-audit --loglevel=error >/tmp/ui-npm.log 2>&1 ) \
  || { tail -20 /tmp/ui-npm.log; die "npm install failed."; }
if ! aws cloudformation describe-stacks --stack-name CDKToolkit >/dev/null 2>&1; then
  info "Bootstrapping CDK in $ACCOUNT/$REGION (one-time)…"
  ( cd "$INFRA" && npx cdk bootstrap "aws://$ACCOUNT/$REGION" >/tmp/ui-cdk-bootstrap.log 2>&1 ) \
    || { tail -20 /tmp/ui-cdk-bootstrap.log; die "CDK bootstrap failed."; }
fi
info "Deploying stack $STACK (first deploy takes ~10-15 min: CloudFront + Lambda@Edge replication)…"
( cd "$INFRA" && npx cdk deploy "$STACK" --require-approval never --outputs-file "$OUTPUTS" "${CTX[@]}" ) \
  >/tmp/ui-cdk-deploy.log 2>&1 || { tail -30 /tmp/ui-cdk-deploy.log; die "cdk deploy failed (full log: /tmp/ui-cdk-deploy.log)."; }

out() { python3 -c "import json,sys;print(json.load(open('$OUTPUTS'))['$STACK']['$1'])"; }
UI_URL=$(out UiUrl); POOL_ID=$(out UserPoolId)
info "UI: $UI_URL"

# --- 4. Users -----------------------------------------------------------------
bold "==> 4/5 Users"
if [ -n "$EMAILS" ]; then
  IFS=',' read -r -a LIST <<< "$EMAILS"
  for e in "${LIST[@]}"; do
    e="$(echo "$e" | tr -d '[:space:]')"; [ -z "$e" ] && continue
    "$ROOT/scripts/add_ui_user.sh" "$e" --pool "$POOL_ID" --group "$GROUP" --region "$REGION"
  done
else
  info "No users invited. Add one later: scripts/add_ui_user.sh <email>"
fi

# --- 5. Verify the gate -------------------------------------------------------
bold "==> 5/5 Verify sign-in gate (anonymous request must NOT be served)"
ok=0
for path in "/" "/_stcore/health"; do
  RES=$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' "$UI_URL$path" || true)
  CODE="${RES%% *}"; LOC="${RES#* }"
  if [ "$CODE" = "200" ]; then
    die "SECURITY: $UI_URL$path returned 200 to an anonymous client — the UI is NOT gated. Do not share the URL; investigate the CloudFront Lambda@Edge association."
  elif printf '%s' "$LOC" | grep -q "/oauth2/authorize"; then
    info "$path → $CODE redirect to Cognito sign-in ✓"; ok=$((ok+1))
  else
    warn "$path → $CODE ${LOC:-(no redirect)} — not the expected sign-in redirect; re-check in a few minutes."
  fi
done

echo
bold "==> Done"
info "Hosted UI: $UI_URL"
info "Sign in with an invited email; Cognito emails a temporary password (must be changed on first sign-in)."
info "Add users:  scripts/add_ui_user.sh <email>      Teardown: scripts/destroy_ui.sh"
[ "$ok" = 2 ] || warn "Gate check did not fully confirm yet — re-run: curl -sI $UI_URL"
