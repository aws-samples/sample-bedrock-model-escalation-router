#!/usr/bin/env bash
#
# Invite a user to the hosted UI (admin-created; there is no self sign-up).
# Creates the Cognito user if needed (Cognito emails a temporary password, which must be
# changed at first sign-in) and adds them to the access group. Safe to re-run.
#
# Usage:
#   scripts/add_ui_user.sh <email> [--pool <user-pool-id>] [--group <name>] [--region <region>]
# Defaults come from ui-infra/outputs.json written by scripts/deploy_ui.sh.

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUTPUTS="$ROOT/ui-infra/outputs.json"
STACK="${UI_STACK_NAME:-RouterHostedUi}"

EMAIL="${1:-}"; [ -n "$EMAIL" ] || { echo "Usage: $0 <email> [--pool ID] [--group NAME] [--region R]" >&2; exit 1; }
shift
POOL=""; GROUP=""; REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"
while [ $# -gt 0 ]; do
  case "$1" in
    --pool) POOL="$2"; shift 2 ;;
    --group) GROUP="$2"; shift 2 ;;
    --region) REGION="$2"; shift 2 ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done
from_outputs() { python3 -c "import json;print(json.load(open('$OUTPUTS'))['$STACK']['$1'])" 2>/dev/null || true; }
[ -n "$POOL" ]  || POOL=$(from_outputs UserPoolId)
[ -n "$GROUP" ] || GROUP=$(from_outputs AccessGroupName)
UI_URL=$(from_outputs UiUrl)
[ -n "$POOL" ] && [ -n "$GROUP" ] || { echo "Error: pool/group unknown — pass --pool and --group, or deploy first." >&2; exit 1; }
[ -n "$REGION" ] || REGION="${POOL%%_*}"   # pool IDs are prefixed with their region

case "$EMAIL" in *@*.*) ;; *) echo "Error: '$EMAIL' doesn't look like an email address." >&2; exit 1 ;; esac

if aws cognito-idp admin-get-user --region "$REGION" --user-pool-id "$POOL" --username "$EMAIL" >/dev/null 2>&1; then
  echo "  $EMAIL already exists in the pool."
else
  aws cognito-idp admin-create-user --region "$REGION" --user-pool-id "$POOL" --username "$EMAIL" \
    --user-attributes Name=email,Value="$EMAIL" Name=email_verified,Value=true \
    --desired-delivery-mediums EMAIL >/dev/null
  echo "  Invited $EMAIL (temporary password sent by email)."
fi
aws cognito-idp admin-add-user-to-group --region "$REGION" --user-pool-id "$POOL" --username "$EMAIL" --group-name "$GROUP"
echo "  $EMAIL is in group '$GROUP' — they can sign in to the hosted UI."
if [ -n "$UI_URL" ]; then
  echo
  echo "  Send this to $EMAIL (Slack / email):"
  echo "  ----------------------------------------------------------------"
  echo "  You're invited to the Model Escalation Router: $UI_URL"
  echo "  Sign in with $EMAIL (lowercase). Your temporary password arrives in a"
  echo "  separate email from no-reply@verificationemail.com — check spam/quarantine."
  echo "  You'll set a new password at first sign-in."
  echo "  ----------------------------------------------------------------"
fi
