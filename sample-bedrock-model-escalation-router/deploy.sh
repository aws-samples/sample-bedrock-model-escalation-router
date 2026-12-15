#!/usr/bin/env bash
#
# AI Governance Platform — one-shot deploy script.
# Checks prerequisites, verifies Bedrock model access, then deploys the CDK stack.
#
# Usage:  ./deploy.sh
#
set -euo pipefail

# ---------- args ----------
REGION_FLAG=""
while [ $# -gt 0 ]; do
  case "$1" in
    --region) REGION_FLAG="$2"; shift 2 ;;
    --region=*) REGION_FLAG="${1#*=}"; shift ;;
    -h|--help)
      echo "Usage: ./deploy.sh [--region <aws-region>]"
      echo "  Region is resolved from: --region flag > AWS_REGION env > AWS CLI config > prompt."
      exit 0 ;;
    *) echo "Unknown option: $1 (try --help)"; exit 1 ;;
  esac
done

# ---------- pretty output helpers ----------
GREEN='\033[0;32m'; RED='\033[0;31m'; YELLOW='\033[1;33m'; BLUE='\033[0;34m'; BOLD='\033[1m'; NC='\033[0m'
ok()   { echo -e "${GREEN}✓${NC} $1"; }
warn() { echo -e "${YELLOW}!${NC} $1"; }
err()  { echo -e "${RED}✗${NC} $1"; }
info() { echo -e "${BLUE}→${NC} $1"; }
step() { echo -e "\n${BOLD}$1${NC}"; }

FAILED=0

# Model IDs the platform can route to (Bedrock inference profiles).
# Must match the catalog in lambda/router/config.py + dashboard/app.py.
# The first 3 are the default tiers (required); the rest are selectable in the
# dashboard dropdowns and are checked as "recommended".
REQUIRED_MODELS=(
  "us.amazon.nova-micro-v1:0"        # classify + judge engine — used on EVERY request
  "us.amazon.nova-pro-v1:0"          # default Tier 1
  "us.anthropic.claude-sonnet-4-6"   # default Tier 2
  "us.anthropic.claude-opus-4-8"     # default Tier 3
)
OPTIONAL_MODELS=(
  "us.amazon.nova-lite-v1:0"
  "us.anthropic.claude-haiku-4-5-20251001-v1:0"
  "us.meta.llama3-3-70b-instruct-v1:0"
  "us.meta.llama4-maverick-17b-instruct-v1:0"
  "us.mistral.pixtral-large-2502-v1:0"
)

# Candidate models for the classify/judge helper step, cheapest first.
# A low-cost model is recommended here — these run on EVERY request but only
# read/score short text, so they don't need to be powerful. Format: "id|label|blended $/1M".
HELPER_CANDIDATES=(
  "us.amazon.nova-micro-v1:0|Nova Micro|~\$0.09"
  "us.amazon.nova-lite-v1:0|Nova Lite|~\$0.15"
  "us.meta.llama4-maverick-17b-instruct-v1:0|Llama 4 Maverick|~\$0.61"
  "us.anthropic.claude-haiku-4-5-20251001-v1:0|Claude Haiku 4.5|~\$3.00"
)
HELPER_DEFAULT="us.amazon.nova-micro-v1:0"

echo -e "${BOLD}AI Governance Platform — Deployment${NC}"
echo "This will check prerequisites and deploy the full stack to your AWS account."

# ---------- 1. Tooling checks ----------
step "1. Checking required tools"

check_cmd() {
  if command -v "$1" >/dev/null 2>&1; then
    ok "$1 found ($(eval "$2" 2>&1 | head -1))"
  else
    err "$1 not found — $3"
    FAILED=1
  fi
}

check_cmd node "node --version" "install Node.js 18+ from https://nodejs.org"
check_cmd npm "npm --version" "comes with Node.js"
check_cmd aws "aws --version" "install AWS CLI: https://aws.amazon.com/cli/"

# Docker must be running (CDK builds Lambda + dashboard images).
if command -v docker >/dev/null 2>&1; then
  if docker info >/dev/null 2>&1; then
    ok "docker is running"
  else
    err "docker is installed but not running — start Docker Desktop and re-run"
    FAILED=1
  fi
else
  err "docker not found — install Docker Desktop: https://docker.com"
  FAILED=1
fi

if [ "$FAILED" -eq 1 ]; then
  err "Fix the issues above and re-run ./deploy.sh"
  exit 1
fi

# ---------- 2. AWS credentials & region ----------
step "2. Checking AWS credentials"

if ! aws sts get-caller-identity >/dev/null 2>&1; then
  err "AWS credentials not configured or expired. Run 'aws configure' or refresh your session."
  exit 1
fi

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
IDENTITY=$(aws sts get-caller-identity --query Arn --output text)
ok "Authenticated as: $IDENTITY"
ok "Account: $ACCOUNT"

# Resolve region: --region flag > AWS_REGION env > configured region > default.
REGION="${REGION_FLAG:-${AWS_REGION:-$(aws configure get region 2>/dev/null || true)}}"
REGION="${REGION:-us-west-2}"

# Always show the region and let the user confirm or override it.
info "Detected region: ${BOLD}$REGION${NC}"
read -rp "$(echo -e "${YELLOW}?${NC} Deploy to this region? Press Enter to accept, or type a different region: ")" REGION_OVERRIDE
if [ -n "$REGION_OVERRIDE" ]; then
  REGION="$REGION_OVERRIDE"
fi

export AWS_REGION="$REGION"
export CDK_DEFAULT_REGION="$REGION"
export CDK_DEFAULT_ACCOUNT="$ACCOUNT"
ok "Deploying to region: $REGION"
warn "Bedrock models must be enabled in $REGION. This platform uses 'us.*' inference profiles;"
warn "for EU/APAC regions the model IDs in lambda/*/config.py may need an 'eu.'/'apac.' prefix."

# ---------- 3. Bedrock model access ----------
step "3. Checking Bedrock model access in $REGION"

# A lightweight invoke check per model — the only reliable signal of real access.
# AccessDenied => not enabled; Validation/ResourceNotFound => not available here.
check_model() {
  local model="$1"
  local result
  result=$(aws bedrock-runtime converse \
    --region "$REGION" \
    --model-id "$model" \
    --messages '[{"role":"user","content":[{"text":"hi"}]}]' \
    --inference-config '{"maxTokens":5}' 2>&1 || true)
  if echo "$result" | grep -q "AccessDeniedException"; then
    echo "denied"
  elif echo "$result" | grep -qE "ValidationException|ResourceNotFoundException"; then
    echo "unavailable"
  else
    echo "ok"
  fi
}

BEDROCK_OK=1
info "Required models (Nova Micro for classify/judge + the default Tier 1/2/3):"
for MODEL in "${REQUIRED_MODELS[@]}"; do
  STATUS=$(check_model "$MODEL")
  case "$STATUS" in
    ok) ok "$MODEL — accessible" ;;
    denied) err "$MODEL — access NOT enabled"; BEDROCK_OK=0 ;;
    unavailable) err "$MODEL — not available in $REGION"; BEDROCK_OK=0 ;;
  esac
done

info "Optional models (selectable in the dashboard dropdowns):"
for MODEL in "${OPTIONAL_MODELS[@]}"; do
  STATUS=$(check_model "$MODEL")
  case "$STATUS" in
    ok) ok "$MODEL — accessible" ;;
    denied) warn "$MODEL — not enabled (dashboard will error only if a user selects it)" ;;
    unavailable) warn "$MODEL — not available in $REGION" ;;
  esac
done

if [ "$BEDROCK_OK" -eq 0 ]; then
  echo ""
  err "One or more REQUIRED models are not accessible in $REGION."
  echo -e "  ${BOLD}To fix:${NC}"
  echo "  1. Open: https://$REGION.console.aws.amazon.com/bedrock/home?region=$REGION#/modelaccess"
  echo "  2. Click 'Manage model access' (or 'Modify model access')"
  echo "  3. Enable at minimum: Amazon Nova Micro (classify/judge), Nova Pro, Claude Sonnet 4.6, Claude Opus 4.8"
  echo "     (also enable Nova Micro/Lite, Claude Haiku 4.5, Llama, Mistral to use every dropdown option)"
  echo "  4. Wait for status 'Access granted' (usually instant), then re-run ./deploy.sh"
  echo ""
  echo -e "  ${YELLOW}Note:${NC} If your region doesn't offer these models, deploy to us-east-1 or us-west-2:"
  echo "        ./deploy.sh --region us-west-2"
  exit 1
fi

# ---------- 3b. Choose the classify/judge helper model ----------
step "3b. Choose the classify/judge model"
info "This cheap model runs on EVERY request (sizes up the prompt, scores each answer)."
info "A low-cost model is recommended here — it only reads/scores short text."

# Build a menu of candidates the account can actually invoke.
HELPER_MENU_IDS=()
idx=1
for entry in "${HELPER_CANDIDATES[@]}"; do
  cid="${entry%%|*}"; rest="${entry#*|}"; label="${rest%%|*}"; price="${rest#*|}"
  status=$(check_model "$cid")
  if [ "$status" = "ok" ]; then
    HELPER_MENU_IDS+=("$cid")
    tag=""
    [ "$cid" = "$HELPER_DEFAULT" ] && tag=" ${GREEN}(recommended — cheapest)${NC}"
    echo -e "  ${BOLD}$idx${NC}) $label — $price / 1M tokens$tag"
    idx=$((idx + 1))
  fi
done

if [ "${#HELPER_MENU_IDS[@]}" -eq 0 ]; then
  # Nothing accessible from the candidate list — fall back to the default (already access-checked as required).
  HELPER_MODEL_ID="$HELPER_DEFAULT"
  warn "No helper candidates enabled; falling back to $HELPER_DEFAULT"
else
  read -rp "$(echo -e "${YELLOW}?${NC} Pick a number [Enter = recommended]: ")" HELPER_CHOICE
  if [ -z "$HELPER_CHOICE" ]; then
    HELPER_MODEL_ID="$HELPER_DEFAULT"
  elif [[ "$HELPER_CHOICE" =~ ^[0-9]+$ ]] && [ "$HELPER_CHOICE" -ge 1 ] && [ "$HELPER_CHOICE" -le "${#HELPER_MENU_IDS[@]}" ]; then
    HELPER_MODEL_ID="${HELPER_MENU_IDS[$((HELPER_CHOICE - 1))]}"
  else
    warn "Invalid choice; using recommended default"
    HELPER_MODEL_ID="$HELPER_DEFAULT"
  fi
fi
export HELPER_MODEL_ID
ok "Classify/judge model: $HELPER_MODEL_ID"

# ---------- 4. Install CDK deps ----------
step "4. Installing CDK dependencies"
( cd infra && npm install --silent )
ok "Dependencies installed"

# ---------- 5. CDK bootstrap (idempotent) ----------
step "5. Bootstrapping CDK environment"
if aws cloudformation describe-stacks --region "$REGION" --stack-name CDKToolkit >/dev/null 2>&1; then
  ok "CDK already bootstrapped in $REGION"
else
  info "First-time bootstrap for account $ACCOUNT / region $REGION..."
  ( cd infra && npx cdk bootstrap "aws://$ACCOUNT/$REGION" )
  ok "Bootstrap complete"
fi

# ---------- 6. Deploy ----------
step "6. Deploying the stack (this can take 5-10 minutes)"
( cd infra && npx cdk deploy --require-approval never --outputs-file ../cdk-outputs.json )

# ---------- 7. Report ----------
step "Deployment complete!"
DASH_URL=""; POOL_ID=""
if [ -f cdk-outputs.json ] && command -v node >/dev/null 2>&1; then
  DASH_URL=$(node -e "try{const o=require('./cdk-outputs.json');const s=Object.values(o)[0];console.log(s.DashboardUrl||'')}catch(e){}" 2>/dev/null || echo "")
  POOL_ID=$(node -e "try{const o=require('./cdk-outputs.json');const s=Object.values(o)[0];console.log(s.CognitoUserPoolId||'')}catch(e){}" 2>/dev/null || echo "")
  if [ -n "$DASH_URL" ]; then
    echo ""
    echo -e "  ${BOLD}${GREEN}Your dashboard is live:${NC}"
    echo -e "  ${BOLD}$DASH_URL${NC}"
    echo ""
    echo "  (CloudFront may take 1-2 minutes to finish propagating.)"
  fi
fi

# ---------- 8. First-user setup (console-only — no password ever touches a terminal) ----------
step "One more step: create your dashboard logins"
echo "  The dashboard is protected by Amazon Cognito and starts with NO users."
echo "  Everyone signs in — there are two roles, both created the same way:"
echo ""
echo -e "    ${BOLD}admins${NC}  → management portal (set model policy, budgets, metrics, test bench)"
echo -e "    ${BOLD}viewers${NC} → the chatbot experience (ask questions; no governance controls)"
echo ""
echo -e "  ${BOLD}Create at least one admin. In the AWS Console:${NC}"
if [ -n "$POOL_ID" ]; then
  echo "  1. Open: https://$REGION.console.aws.amazon.com/cognito/v2/idp/user-pools/$POOL_ID/users?region=$REGION"
else
  echo "  1. Open the Cognito console → user pool 'ai-governance-dashboard-users'"
fi
echo "  2. Users → Create user:"
echo "       • Don't send an invitation"
echo "       • Choose a username and set a password (8+ chars, upper, lower, digit)"
echo "       • If offered, mark the password as permanent"
echo "  3. Groups → add the user to 'admins' (management) or 'viewers' (chatbot)"
echo "  4. Go to the dashboard URL above and sign in — you land on the right"
echo "     experience automatically based on your group."
echo ""
echo -e "  ${YELLOW}Note:${NC} We intentionally do NOT create a default user or set a password"
echo "  from this script — passwords should never be typed on a command line or"
echo "  logged. You set yours directly in the Console over HTTPS. The admin portal"
echo "  always requires login; viewers (chat users) log in the same way."
echo ""
info "All outputs saved to cdk-outputs.json"
info "To tear everything down later:  cd infra && npx cdk destroy"
