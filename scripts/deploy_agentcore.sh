#!/usr/bin/env bash
#
# One-shot deploy for the AgentCore Model Escalation Router.
#
# Steps (each checked, re-runnable/idempotent):
#   1. Preflight   — AWS CLI, Python >= 3.10, credentials, region.
#   2. Environment — create/reuse a venv, install the agent deps + AgentCore toolkit.
#   3. Memory      — create/reuse the short-term AgentCore Memory resource.
#   4. Configure   — `agentcore configure` (direct code deploy, our own Memory).
#   5. Deploy      — `agentcore deploy` to the AgentCore Runtime (env-injected Memory id).
#   6. Permissions — grant the auto-created execution role Memory access (the gotcha).
#   7. Smoke test  — invoke the deployed runtime once and check for a completed turn.
#   8. Hosted UI   — optional: CloudFront + Cognito + Fargate (scripts/deploy_ui.sh).
#
# Usage:
#   scripts/deploy_agentcore.sh                # region from AWS_REGION or us-west-2
#   scripts/deploy_agentcore.sh us-west-2      # region as an argument
#   scripts/deploy_agentcore.sh --yes          # skip the confirm prompt (CI)
#
# Optional overrides (set in your shell before running; unset = code defaults):
#   TIER_1_MODEL / TIER_2_MODEL / TIER_3_MODEL / HELPER_MODEL_ID   (Bedrock model IDs)
#   TIER1_MAX_SCORE (3) / TIER2_MAX_SCORE (6)   difficulty cut-points on the 0-10 score
#   FAILOPEN_TIER (2) / CONFIDENCE_THRESHOLD (0.7) / MAX_ESCALATION_TIER (3)
#   PER_REQUEST_BUDGET_CAP (1.00) / HISTORY_MAX_TURNS (10)
#   ATTACHMENT_MAX_TOKENS (50000) / ATTACHMENT_MAX_TOTAL_BYTES (10485760)   attachment limits per turn
#   PROMPT_CACHE_TTL (5m)   prompt-cache lifetime for the answer call (E14): 5m, or 1h on Claude models
#   e.g.  TIER_1_MODEL=us.amazon.nova-lite-v1:0 scripts/deploy_agentcore.sh us-west-2
#
# Teardown later:  scripts/destroy_ui.sh; cd agent && ../.venv/bin/agentcore destroy   (plus delete the Memory resource)

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENT_DIR="$ROOT/agent"
VENV="$ROOT/.venv"
AGENT_NAME="${AGENT_NAME:-router}"

ASSUME_YES=0; REGION_ARG=""
for a in "$@"; do case "$a" in -y|--yes) ASSUME_YES=1;; *) REGION_ARG="$a";; esac; done

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
info() { printf '  %s\n' "$1"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$1" >&2; exit 1; }

# --- 1. Preflight ------------------------------------------------------------
bold "==> 1/7 Preflight"
command -v aws >/dev/null || die "AWS CLI not found."
# pick a Python >= 3.10 (Strands requires it)
PYBIN=""
for p in python3.12 python3.11 python3.10 python3; do
  if command -v "$p" >/dev/null 2>&1; then
    v=$("$p" -c 'import sys;print(sys.version_info[0]*100+sys.version_info[1])' 2>/dev/null || echo 0)
    if [ "$v" -ge 310 ]; then PYBIN="$p"; break; fi
  fi
done
[ -n "$PYBIN" ] || die "Need Python >= 3.10 (found none). Install 3.10+ and re-run."
info "Python: $($PYBIN --version 2>&1) ($PYBIN)"

CALLER=$(aws sts get-caller-identity --output text --query 'join(`|`,[Account,Arn])' 2>/dev/null) \
  || die "AWS credentials not configured/expired. Log in (e.g. 'aws sso login') and re-run."
ACCOUNT="${CALLER%%|*}"; ARN="${CALLER#*|}"
info "Account: $ACCOUNT"
info "Identity: $ARN"

REGION="${REGION_ARG:-${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}}"
REGION="${REGION:-us-west-2}"
info "Region: $REGION"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AGENTCORE_SUPPRESS_RECOMMENDATION=1

if [ "$ASSUME_YES" != 1 ]; then
  read -r -p "  Deploy agent '$AGENT_NAME' to $ACCOUNT / $REGION? [y/N] " ok
  case "$ok" in y|Y|yes|YES) ;; *) die "Aborted." ;; esac
fi

# --- 2. Environment ----------------------------------------------------------
bold "==> 2/7 Python environment"
if [ ! -x "$VENV/bin/agentcore" ]; then
  [ -d "$VENV" ] || { info "creating venv"; "$PYBIN" -m venv "$VENV"; }
  info "installing agent deps + AgentCore starter toolkit (quiet)…"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q -r "$AGENT_DIR/requirements.txt" bedrock-agentcore-starter-toolkit \
      -r "$ROOT/ui/requirements.txt"
fi
AGENTCORE="$VENV/bin/agentcore"
PYVENV="$VENV/bin/python"
[ -x "$AGENTCORE" ] || die "AgentCore toolkit not found in the venv ($AGENTCORE)."
info "toolkit: ok"

# --- 3. Memory ---------------------------------------------------------------
bold "==> 3/7 AgentCore Memory (short-term, session context)"
MEM_OUT=$(AWS_REGION="$REGION" "$PYVENV" "$ROOT/scripts/setup_memory.py" "$REGION")
echo "$MEM_OUT" | sed -n 's/^  /    /p' | tail -3
MEM_ID=$(echo "$MEM_OUT" | grep -m1 '^export AGENTCORE_MEMORY_ID=' | cut -d= -f2)
[ -n "$MEM_ID" ] || die "Could not determine Memory id from setup_memory.py output."
MEM_ARN="arn:aws:bedrock-agentcore:${REGION}:${ACCOUNT}:memory/${MEM_ID}"
info "Memory: $MEM_ID"

# --- 4. Configure ------------------------------------------------------------
# -rha: the Runtime accepts the caller-identity and email headers set by the optional model-API
# gateway (scripts/deploy_gateway.sh, E16; the email is a request label only, E17). Additive: the
# hosted UI does not send them and is unaffected.
bold "==> 4/7 Configure (direct code deploy; using our own Memory)"
# On a redeploy, reuse the live Runtime's execution role (re-running configure would
# otherwise reset it to auto-create and could mint a second role). First deploy: auto-create.
ROLE_ARGS=()
YAML="$AGENT_DIR/.bedrock_agentcore.yaml"
if [ -f "$YAML" ]; then
  EXISTING_ID=$(grep -m1 -oE 'agent_id: [A-Za-z0-9_-]+' "$YAML" | awk '{print $2}' || true)
  if [ -n "$EXISTING_ID" ]; then
    EXISTING_ROLE=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$EXISTING_ID" \
      --region "$REGION" --query roleArn --output text 2>/dev/null || true)
    if [ -n "$EXISTING_ROLE" ] && [ "$EXISTING_ROLE" != "None" ]; then
      ROLE_ARGS=(-er "$EXISTING_ROLE")
      info "redeploy: reusing execution role ${EXISTING_ROLE##*/}"
    fi
  fi
fi
# `yes` is SIGPIPE'd when configure exits; guard it so `set -o pipefail` doesn't misreport.
( cd "$AGENT_DIR" && { yes "" 2>/dev/null || true; } | "$AGENTCORE" configure \
    -e agent.py -n "$AGENT_NAME" -dm -rf requirements.txt ${ROLE_ARGS[@]+"${ROLE_ARGS[@]}"} \
    -rha "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserId,X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserEmail" \
    >/tmp/agentcore-configure.log 2>&1 ) \
  || { tail -20 /tmp/agentcore-configure.log; die "configure failed."; }
info "configured (agent/.bedrock_agentcore.yaml)"

# --- 5. Deploy ---------------------------------------------------------------
bold "==> 5/7 Deploy to AgentCore Runtime"
# Required env, plus any optional routing/model overrides set in the caller's shell
# (unset ones fall back to the defaults in agent/config.py and the classifier).
ENV_ARGS=(--env "AGENTCORE_MEMORY_ID=$MEM_ID" --env "AWS_REGION=$REGION")
for var in TIER_1_MODEL TIER_2_MODEL TIER_3_MODEL HELPER_MODEL_ID \
           TIER1_MAX_SCORE TIER2_MAX_SCORE FAILOPEN_TIER CONFIDENCE_THRESHOLD \
           MAX_ESCALATION_TIER PER_REQUEST_BUDGET_CAP HISTORY_MAX_TURNS TRIVIAL_MAX_SCORE \
           ATTACHMENT_MAX_TOKENS ATTACHMENT_MAX_TOTAL_BYTES PROMPT_CACHE_TTL; do
  if [ -n "${!var:-}" ]; then
    ENV_ARGS+=(--env "$var=${!var}")
    info "override: $var=${!var}"
  fi
done
( cd "$AGENT_DIR" && "$AGENTCORE" deploy "${ENV_ARGS[@]}" \
    --auto-update-on-conflict 2>&1 ) | tail -6

YAML="$AGENT_DIR/.bedrock_agentcore.yaml"
RUNTIME_ARN=$(grep -oE 'arn:aws:bedrock-agentcore:[a-z0-9-]+:[0-9]+:runtime/[A-Za-z0-9_-]+' "$YAML" | head -1)
ROLE_ARN=$(grep -oE 'arn:aws:iam::[0-9]+:role/[A-Za-z0-9_+=,.@/-]+' "$YAML" | head -1)
ROLE_NAME="${ROLE_ARN##*/}"
[ -n "$ROLE_NAME" ] || die "Could not find the execution role in $YAML."
info "Runtime: ${RUNTIME_ARN:-<see agentcore status>}"
info "Exec role: $ROLE_NAME"

# --- 6. Permissions (grant the exec role access to OUR Memory) ---------------
bold "==> 6/7 Grant execution role access to Memory"
aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name RouterMemoryAccess \
  --policy-document "{\"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",\"Action\":[\"bedrock-agentcore:CreateEvent\",\"bedrock-agentcore:ListEvents\",\"bedrock-agentcore:GetEvent\"],\"Resource\":[\"$MEM_ARN\",\"$MEM_ARN/*\"]}]}"
info "attached RouterMemoryAccess to $ROLE_NAME (waiting 12s for IAM propagation)"
sleep 12

# --- 7. Smoke test -----------------------------------------------------------
bold "==> 7/7 Smoke test"
SID="deploy-smoke-$(date +%s)"
OUT=$( cd "$AGENT_DIR" && "$AGENTCORE" invoke \
  "{\"prompt\":\"Reply with the single word: ready\",\"session_id\":\"$SID\",\"actor_id\":\"deploy\"}" 2>&1 || true )
if echo "$OUT" | grep -q '"type": "done"'; then
  info "invoke OK — router responded and completed a turn."
else
  info "invoke did not return a 'done' event; check: cd agent && ../.venv/bin/agentcore status"
fi

echo
bold "==> Done"
info "Runtime ARN: ${RUNTIME_ARN:-<agentcore status>}"
info "Memory id:   $MEM_ID   (region $REGION)"
info "Invoke:      cd agent && ../.venv/bin/agentcore invoke '{\"prompt\":\"...\",\"session_id\":\"<conv-id>\",\"actor_id\":\"<user>\"}'"
info "Hosted UI:   scripts/deploy_ui.sh         (CloudFront + Cognito sign-in + Fargate)"
info "Status:      cd agent && ../.venv/bin/agentcore status     Teardown: scripts/destroy_ui.sh, then ../.venv/bin/agentcore destroy"

# --- 8. Optional: hosted UI (CloudFront + Cognito + Fargate) -----------------
if [ "$ASSUME_YES" != 1 ]; then
  echo
  bold "==> 8/8 Hosted UI (optional)"
  info "Shareable, sign-in protected UI: CloudFront + Cognito → internal ALB → ECS Fargate."
  read -r -p "  Deploy the hosted UI now? [y/N] " hosted
  case "$hosted" in
    y|Y|yes|YES) AGENT_RUNTIME_ARN="$RUNTIME_ARN" "$ROOT/scripts/deploy_ui.sh" "$REGION" ;;
    *) info "Skipped. Deploy it later with: scripts/deploy_ui.sh $REGION" ;;
  esac
fi
