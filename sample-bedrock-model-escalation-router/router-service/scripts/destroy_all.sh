#!/usr/bin/env bash
#
# Tear down everything the deploy scripts created for the AgentCore Model Escalation Router:
#
#   0. Model endpoint scripts/gateway_setup.py down: the AgentCore Gateway and its target, the
#                     interceptor Lambda, its two IAM roles, and the API app client in the UI's
#                     user pool (first: the client lives in that pool, the target calls the Runtime).
#   1. Hosted UI      scripts/destroy_ui.sh: CloudFront, Lambda@Edge, ALB, Fargate, VPC, and the
#                     Cognito user pool only if the stack created it (it asks its own confirm).
#   2. Observability  the ModelRouter dashboards and the classifier fail-open alarm.
#   3. Memory         the AgentCore Memory resource the Runtime uses (all stored conversations).
#   4. Runtime        `agentcore destroy`: Runtime, endpoint, code artifacts in S3, CodeBuild
#                     project, and the execution role (with its RouterMemoryAccess policy).
#   5. Logs           the Runtime log groups, plus the Lambda log groups the UI stack leaves
#                     behind (Lambda@Edge replica logs in every region). KEEP_LOGS=1 keeps them.
#
# How the AgentCore resources are identified (they are not in a CloudFormation stack):
#   - Model endpoint: the ids deploy_gateway.sh recorded in gateway/.deployed.json (or an explicit
#     GATEWAY_ID=...). Each is checked (project tags, name, the gateway's role, interceptor, app
#     client and user pool, its targets pointing at the recorded Runtime); any mismatch stops the
#     script before deleting.
#   - Runtime: the agent_id that deploy_agentcore.sh recorded in agent/.bedrock_agentcore.yaml.
#     The script checks it is in this account, is named $AGENT_NAME, and still has the
#     execution role recorded in that file. Any mismatch stops the script before deleting.
#   - Memory: the AGENTCORE_MEMORY_ID set on that Runtime (never a lookup by name), or an
#     explicit MEMORY_ID=... you pass in. Deleted before the Runtime so the id is never lost.
#   - Execution role: kept if any other Runtime in this region uses it.
#   - The plan, including `agentcore destroy --dry-run`, is shown before you confirm.
#
# Re-runnable: each step skips what is already gone. If the UI stack fails on the Lambda@Edge
# replicas, steps 2-5 still run; wait ~1 hour and run this script again to finish the UI.
# Kept on purpose (shared): the CDK bootstrap stack, the AgentCore S3 sources bucket, and the
# account-wide aws/spans log group.
#
# Usage: scripts/destroy_all.sh [region] [--dry-run]
#   --dry-run   show what would be deleted, then exit without deleting anything
#
# Optional env: UI_STACK_NAME (RouterHostedUi)  AGENT_NAME (router)  DASHBOARD_NAME (ModelRouter)
#               MEMORY_ID (only if the Runtime is already gone)  KEEP_LOGS=1
#               GATEWAY_ID (only if gateway/.deployed.json is missing)

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
AGENT_DIR="$ROOT/agent"
AGENTCORE="$ROOT/.venv/bin/agentcore"
YAML="$AGENT_DIR/.bedrock_agentcore.yaml"
UI_STACK="${UI_STACK_NAME:-RouterHostedUi}"
AGENT_NAME="${AGENT_NAME:-router}"
DASHBOARD="${DASHBOARD_NAME:-ModelRouter}"
ALARM="ModelRouter-ClassifierFailOpen"
KEEP_LOGS="${KEEP_LOGS:-0}"
GW_RECORD="$ROOT/gateway/.deployed.json"
GW_SETUP="$ROOT/scripts/gateway_setup.py"
PY="$ROOT/.venv/bin/python"

DRY_RUN=0; REGION_ARG=""
for a in "$@"; do case "$a" in --dry-run) DRY_RUN=1 ;; *) REGION_ARG="$a" ;; esac; done

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
info() { printf '  %s\n' "$1"; }
warn() { printf '  \033[33mWarning:\033[0m %s\n' "$1"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$1" >&2; exit 1; }
clean() { if [ "$1" = None ] || [ "$1" = null ]; then echo ""; else echo "$1"; fi; }

# --- Preflight ---------------------------------------------------------------
command -v aws >/dev/null || die "AWS CLI not found."
ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) \
  || die "AWS credentials not configured/expired. Log in and re-run."
REGION="${REGION_ARG:-${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}}"
REGION="${REGION:-us-west-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION" AGENTCORE_SUPPRESS_RECOMMENDATION=1 KEEP_LOGS

# --- Find what exists --------------------------------------------------------
# Model endpoint: only what deploy_gateway.sh recorded (or GATEWAY_ID), verified by gateway_setup.py.
GW_RECORDED=0; GW_PLAN=""
if [ -f "$GW_RECORD" ] || [ -n "${GATEWAY_ID:-}" ]; then
  GW_RECORDED=1
  [ -x "$PY" ] || die "A model endpoint is recorded, but the venv is missing ($PY). Create it (scripts/deploy_agentcore.sh step 2) and re-run."
  GW_PLAN=$("$PY" "$GW_SETUP" plan 2>&1) || { printf '%s\n' "$GW_PLAN" >&2; die "Model endpoint check failed (above). Nothing was deleted."; }
fi

ui_status() {
  aws cloudformation describe-stacks --stack-name "$UI_STACK" \
    --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo GONE
}
UI_STATUS=$(ui_status)

DASHES=""
for d in "$DASHBOARD" "${DASHBOARD}-Engineering"; do
  aws cloudwatch get-dashboard --dashboard-name "$d" >/dev/null 2>&1 && DASHES="$DASHES $d"
done
DASHES="${DASHES# }"
ALARM_COUNT=$(aws cloudwatch describe-alarms --alarm-names "$ALARM" \
  --query 'length(MetricAlarms)' --output text 2>/dev/null || echo 0)

# Runtime: only the one recorded in the local config, checked against AWS.
RT_ID=""; RT_ARN=""; RT_ROLE=""; RT_LIVE=0; ROLE_SHARED=""
if [ -f "$YAML" ]; then
  RT_ID=$(clean "$(grep -m1 -oE 'agent_id: [A-Za-z0-9_-]+' "$YAML" | awk '{print $2}' || true)")
  RT_ARN=$(grep -m1 -oE 'arn:aws[a-z-]*:bedrock-agentcore:[a-z0-9-]+:[0-9]+:runtime/[A-Za-z0-9_-]+' "$YAML" || true)
  RT_ROLE=$(grep -m1 -oE 'arn:aws[a-z-]*:iam::[0-9]+:role/[A-Za-z0-9_+=,.@/-]+' "$YAML" || true)
fi
if [ -n "$RT_ID" ]; then
  ARN_ACCOUNT=$(echo "$RT_ARN" | cut -d: -f5); ARN_REGION=$(echo "$RT_ARN" | cut -d: -f4)
  [ -n "$RT_ARN" ] || die "agent_id $RT_ID is in $YAML but its ARN is not. Check the file before deleting."
  [ "$ARN_ACCOUNT" = "$ACCOUNT" ] \
    || die "Runtime $RT_ID belongs to account $ARN_ACCOUNT, but your credentials are for $ACCOUNT."
  [ "$ARN_REGION" = "$REGION" ] \
    || die "Runtime $RT_ID is in $ARN_REGION, not $REGION. Run: scripts/destroy_all.sh $ARN_REGION"
  case "$RT_ARN" in */"$RT_ID") ;; *) die "agent_id $RT_ID does not match agent_arn $RT_ARN in $YAML." ;; esac

  LIVE=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RT_ID" \
    --query '[agentRuntimeName, roleArn, environmentVariables.AGENTCORE_MEMORY_ID]' --output text 2>/dev/null || true)
  if [ -n "$LIVE" ]; then
    RT_LIVE=1
    read -r LIVE_NAME LIVE_ROLE LIVE_MEM <<<"$LIVE"
    [ "$LIVE_NAME" = "$AGENT_NAME" ] \
      || die "Runtime $RT_ID is named '$LIVE_NAME', expected '$AGENT_NAME'. Not deleting."
    [ -z "$RT_ROLE" ] || [ "$LIVE_ROLE" = "$RT_ROLE" ] \
      || die "Runtime $RT_ID uses role $LIVE_ROLE, but $YAML records $RT_ROLE. Not deleting."
    RT_ROLE="${RT_ROLE:-$LIVE_ROLE}"
    MEM_FROM_RT=$(clean "$LIVE_MEM")
  fi

  # Keep the execution role if any other Runtime in this region uses it.
  if [ -n "$RT_ROLE" ]; then
    for other in $(clean "$(aws bedrock-agentcore-control list-agent-runtimes \
        --query 'agentRuntimes[].agentRuntimeId' --output text 2>/dev/null || true)"); do
      [ "$other" = "$RT_ID" ] && continue
      r=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$other" \
        --query roleArn --output text 2>/dev/null || true)
      [ "$r" = "$RT_ROLE" ] && ROLE_SHARED="$ROLE_SHARED $other"
    done
    ROLE_SHARED="${ROLE_SHARED# }"
  fi
fi

# Memory: the id the Runtime itself uses, or one you name explicitly. Never guessed by name.
MEM_ID="${MEMORY_ID:-${MEM_FROM_RT:-}}"; MEM_SRC=""
[ -n "${MEMORY_ID:-}" ] && MEM_SRC="from MEMORY_ID"
[ -z "${MEMORY_ID:-}" ] && [ -n "$MEM_ID" ] && MEM_SRC="used by Runtime $RT_ID"
if [ -n "$MEM_ID" ]; then
  aws bedrock-agentcore-control get-memory --memory-id "$MEM_ID" >/dev/null 2>&1 \
    || { info "Memory $MEM_ID not found - already gone"; MEM_ID=""; }
fi

RT_LOGS=""
if [ "$KEEP_LOGS" != 1 ] && [ -n "$RT_ID" ]; then
  RT_LOGS=$(clean "$(aws logs describe-log-groups --log-group-name-prefix "/aws/bedrock-agentcore/runtimes/${RT_ID}-" \
    --query 'logGroups[].logGroupName' --output text 2>/dev/null || true)")
fi

# --- Plan --------------------------------------------------------------------
bold "Plan for $ACCOUNT / $REGION"
if [ "$GW_RECORDED" = 1 ]; then
  info "Model endpoint (gateway; recorded ids, verified):"
  printf '%s\n' "$GW_PLAN" | sed 's/^ */               /'
else
  info "Model endpoint none recorded (gateway/.deployed.json not found)"
fi
info "UI stack     ${UI_STACK} ($UI_STATUS)$( [ "$UI_STATUS" = GONE ] && echo ' - nothing to do' || echo ' - destroy_ui.sh asks its own confirm')"
info "Dashboards   ${DASHES:-none found}"
info "Alarm        $( [ "$ALARM_COUNT" != 0 ] && echo "$ALARM" || echo 'none found')"
info "Memory       ${MEM_ID:-none found}$( [ -n "$MEM_ID" ] && echo " ($MEM_SRC) - ALL stored conversations")"
if [ -z "$RT_ID" ]; then
  info "Runtime      none recorded in $YAML"
else
  info "Runtime      $RT_ID ($( [ "$RT_LIVE" = 1 ] && echo "name $AGENT_NAME, account and role verified" || echo 'not found in AWS; clears local config, role and S3 artifacts'))"
  info "Exec role    ${RT_ROLE##*/}$( [ -n "$ROLE_SHARED" ] && echo " - KEPT, also used by: $ROLE_SHARED")"
fi
if [ "$KEEP_LOGS" = 1 ]; then
  info "Log groups   kept (KEEP_LOGS=1)"
else
  info "Log groups   ${RT_LOGS:-no Runtime log groups found}"
  info "             + /aws/lambda/${UI_STACK}-* here and Lambda@Edge replica logs in every region, once the UI is gone"
fi
if [ -n "$RT_ID" ] && [ -z "$ROLE_SHARED" ] && [ -x "$AGENTCORE" ]; then
  echo; info "agentcore destroy --dry-run says:"
  ( cd "$AGENT_DIR" && "$AGENTCORE" destroy --agent "$AGENT_NAME" --dry-run 2>&1 ) | sed 's/^/    /' || true
fi
echo
if [ "$DRY_RUN" = 1 ]; then echo "Dry run - nothing deleted."; exit 0; fi
if [ "$GW_RECORDED" = 0 ] && [ "$UI_STATUS" = GONE ] && [ -z "$DASHES" ] && [ "$ALARM_COUNT" = 0 ] && [ -z "$RT_ID" ] \
   && [ -z "$MEM_ID" ] && [ -z "$RT_LOGS" ] && [ "$KEEP_LOGS" = 1 ]; then
  echo "Nothing to delete."; exit 0
fi
read -r -p "  Type DESTROY to confirm: " confirm
[ "$confirm" = DESTROY ] || { echo "Aborted."; exit 1; }

FAILED=0

# --- 0. Model endpoint (before the UI pool and the Runtime it depends on) -----
bold "==> 1/6 Model endpoint (gateway)"
if [ "$GW_RECORDED" = 0 ]; then
  info "none recorded"
elif "$PY" "$GW_SETUP" down; then
  info "model endpoint removed"
else
  die "Model endpoint teardown failed (above). Nothing else was deleted; fix and re-run."
fi

# --- 1. Hosted UI ------------------------------------------------------------
bold "==> 2/6 Hosted UI"
if [ "$UI_STATUS" = GONE ]; then
  info "already gone"
else
  "$ROOT/scripts/destroy_ui.sh" "$REGION" || true
  UI_STATUS=$(ui_status)
  case "$UI_STATUS" in
    GONE) info "UI stack deleted" ;;
    DELETE_FAILED|DELETE_IN_PROGRESS)
      warn "UI stack is $UI_STATUS (usually Lambda@Edge replicas still clearing). Continuing with the rest." ;;
    *) die "UI stack is still $UI_STATUS (delete not confirmed). Nothing else was deleted." ;;
  esac
fi

# --- 2. Dashboards and alarm -------------------------------------------------
bold "==> 3/6 Dashboards and alarm"
if [ -n "$DASHES" ]; then
  # shellcheck disable=SC2086  # intentional split: dashboard names have no spaces
  if aws cloudwatch delete-dashboards --dashboard-names $DASHES; then info "deleted dashboards: $DASHES"
  else warn "could not delete dashboards"; FAILED=1; fi
else
  info "dashboards already gone"
fi
if [ "$ALARM_COUNT" != 0 ]; then
  if aws cloudwatch delete-alarms --alarm-names "$ALARM"; then info "deleted alarm: $ALARM"
  else warn "could not delete alarm"; FAILED=1; fi
else
  info "alarm already gone"
fi

# --- 3. AgentCore Memory (before the Runtime, so its id is never lost) -------
bold "==> 4/6 AgentCore Memory"
if [ -z "$MEM_ID" ]; then
  info "no Memory to delete"
elif aws bedrock-agentcore-control delete-memory --memory-id "$MEM_ID" >/dev/null; then
  info "Memory $MEM_ID deleting (finishes in the background)"
else
  warn "could not delete Memory $MEM_ID"; FAILED=1
fi

# --- 4. AgentCore Runtime ----------------------------------------------------
bold "==> 5/6 AgentCore Runtime"
if [ -z "$RT_ID" ]; then
  info "no Runtime recorded - already gone"
elif [ -n "$ROLE_SHARED" ]; then
  # agentcore destroy would delete the shared role, so remove only the Runtime itself.
  if aws bedrock-agentcore-control delete-agent-runtime --agent-runtime-id "$RT_ID" >/dev/null; then
    info "Runtime $RT_ID deleted; role ${RT_ROLE##*/} kept (used by $ROLE_SHARED)"
    info "Remove its RouterMemoryAccess policy by hand if no longer needed:"
    info "  aws iam delete-role-policy --role-name ${RT_ROLE##*/} --policy-name RouterMemoryAccess"
  else
    warn "could not delete Runtime $RT_ID"; FAILED=1
  fi
elif [ ! -x "$AGENTCORE" ]; then
  warn "AgentCore toolkit not found ($AGENTCORE). Create the venv (scripts/deploy_agentcore.sh step 2) and re-run."
  FAILED=1
elif ( cd "$AGENT_DIR" && "$AGENTCORE" destroy --agent "$AGENT_NAME" --force ); then
  info "Runtime $RT_ID deleted"
else
  warn "agentcore destroy failed (see output above)"; FAILED=1
fi

# --- 5. Log groups -----------------------------------------------------------
bold "==> 6/6 Log groups"
del_log() {  # region, log group
  if aws logs delete-log-group --region "$1" --log-group-name "$2"; then info "deleted $2 ($1)"
  else warn "could not delete $2 ($1)"; FAILED=1; fi
}
if [ "$KEEP_LOGS" = 1 ]; then
  info "kept (KEEP_LOGS=1)"
else
  for lg in $RT_LOGS; do del_log "$REGION" "$lg"; done
  if [ "$(ui_status)" = GONE ]; then
    # Lambda creates these log groups itself, so they outlive the stack. Lambda@Edge replicas
    # log to /aws/lambda/us-east-1.<function> in whichever region served the request.
    for lg in $(clean "$(aws logs describe-log-groups --log-group-name-prefix "/aws/lambda/${UI_STACK}-" \
        --query 'logGroups[].logGroupName' --output text 2>/dev/null || true)"); do
      del_log "$REGION" "$lg"
    done
    info "checking every region for Lambda@Edge replica logs…"
    for r in $(aws ec2 describe-regions --query 'Regions[].RegionName' --output text); do
      for lg in $(clean "$(aws logs describe-log-groups --region "$r" \
          --log-group-name-prefix "/aws/lambda/us-east-1.${UI_STACK}-" \
          --query 'logGroups[].logGroupName' --output text 2>/dev/null || true)"); do
        del_log "$r" "$lg"
      done
    done
  else
    info "UI stack not gone yet - its Lambda logs are cleaned on the next run"
  fi
fi

# --- Summary -----------------------------------------------------------------
echo
if [ "$(ui_status)" != GONE ]; then
  bold "==> Not finished: UI stack $UI_STACK is $(ui_status)"
  info "Lambda@Edge replicas take ~1 hour (sometimes more) to clear. Then run: scripts/destroy_all.sh $REGION"
  exit 1
fi
if [ "$FAILED" = 1 ]; then
  bold "==> Done with warnings (see above)"; exit 1
fi
bold "==> Done - everything removed"
