#!/usr/bin/env bash
#
# Deploy routing observability (E11) for the AgentCore Model Escalation Router:
#
#   1. Preflight  — AWS CLI, credentials, region, Runtime (→ its log group and tier models).
#   2. Alarm      — classifier fail-open rate (the silent failure: every request starts on the
#                   fallback tier and routing stops being cost-aware).
#   3. Dashboards — "ModelRouter"             executive (spend, estimated savings, model mix)
#                                             + operations (health, latency, alarm)
#                   "ModelRouter-Engineering" routing internals (start vs. answering model,
#                                             escalation, judge, tokens, recent turns)
#   4. Retention  — optional: set a retention period on the Runtime log group.
#
# Re-runnable: dashboards and alarm are overwritten in place. Needs no agent redeploy —
# the agent already writes the metrics (agent/telemetry.py). Charts are labeled by model
# name and discover models automatically, so reassigning a tier needs no dashboard change.
#
# Usage:
#   scripts/deploy_dashboard.sh [region]
#
# Optional env:
#   DASHBOARD_NAME        default: ModelRouter (engineering view: <name>-Engineering)
#   ALARM_SNS_TOPIC_ARN   notify this SNS topic when the alarm fires (default: console only)
#   FAILOPEN_ALARM_PCT    alarm when > this % of turns fail open in 5 minutes (default: 10)
#   FAILOPEN_MIN_TURNS    ignore 5-minute windows with fewer turns than this (default: 5)
#   LOG_RETENTION_DAYS    set Runtime log retention (e.g. 30). Unset = leave unchanged.
#                         Note: logs older than the period are deleted by CloudWatch.
#
# Teardown:
#   aws cloudwatch delete-dashboards --dashboard-names ModelRouter ModelRouter-Engineering
#   aws cloudwatch delete-alarms --alarm-names ModelRouter-ClassifierFailOpen

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DASHBOARD="${DASHBOARD_NAME:-ModelRouter}"
ENG_DASHBOARD="${DASHBOARD}-Engineering"
ALARM="ModelRouter-ClassifierFailOpen"
PCT="${FAILOPEN_ALARM_PCT:-10}"
MIN_TURNS="${FAILOPEN_MIN_TURNS:-5}"

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
info() { printf '  %s\n' "$1"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$1" >&2; exit 1; }

# --- 1. Preflight ------------------------------------------------------------
bold "==> 1/4 Preflight"
command -v aws >/dev/null || die "AWS CLI not found."
command -v python3 >/dev/null || die "python3 not found (used to build the dashboard JSON)."
ACCOUNT=$(aws sts get-caller-identity --query Account --output text 2>/dev/null) \
  || die "AWS credentials not configured/expired. Log in and re-run."
REGION="${1:-${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}}"
REGION="${REGION:-us-west-2}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"

YAML="$ROOT/agent/.bedrock_agentcore.yaml"
RT_ID=$( [ -f "$YAML" ] && grep -m1 -oE 'agent_id: [A-Za-z0-9_-]+' "$YAML" | awk '{print $2}' || true)
[ -n "$RT_ID" ] || die "No Runtime id in $YAML. Deploy the agent first (scripts/deploy_agentcore.sh)."
LOG_GROUP="/aws/bedrock-agentcore/runtimes/${RT_ID}-DEFAULT"
aws logs describe-log-groups --log-group-name-prefix "$LOG_GROUP" --query 'logGroups[0].logGroupName' \
  --output text 2>/dev/null | grep -qx "$LOG_GROUP" || die "Log group $LOG_GROUP not found (has the Runtime been invoked?)."
# The Runtime's model overrides (if any), so headline labels name the configured models.
RT_ENV=$(aws bedrock-agentcore-control get-agent-runtime --agent-runtime-id "$RT_ID" \
  --query 'environmentVariables' --output json 2>/dev/null || echo '{}')
info "Account: $ACCOUNT   Region: $REGION   Runtime: $RT_ID"
info "Log group: $LOG_GROUP"

# --- 2. Alarm ------------------------------------------------------------------
bold "==> 2/4 Alarm '$ALARM' (> ${PCT}% of turns fail open in 5 min, min ${MIN_TURNS} turns)"
METRICS=$(PCT="$PCT" MIN_TURNS="$MIN_TURNS" python3 - <<'PY'
import json, os
q = lambda i, n: {"Id": i, "ReturnData": False,
                  "MetricStat": {"Metric": {"Namespace": "ModelRouter", "MetricName": n}, "Period": 300, "Stat": "Sum"}}
print(json.dumps([
    q("f", "ClassifierFailOpen"), q("t", "Turns"),
    {"Id": "rate", "ReturnData": True, "Label": "Classifier fail-open %",
     "Expression": f"IF(t >= {int(os.environ['MIN_TURNS'])}, 100*f/t, 0)"},
]))
PY
)
ACTIONS=()
[ -n "${ALARM_SNS_TOPIC_ARN:-}" ] && ACTIONS=(--alarm-actions "$ALARM_SNS_TOPIC_ARN" --ok-actions "$ALARM_SNS_TOPIC_ARN")
aws cloudwatch put-metric-alarm --alarm-name "$ALARM" \
  --alarm-description "Classifier failing open: requests start on the fallback tier, routing is not cost-aware. Check the helper model (throttling/outage) and Runtime logs." \
  --metrics "$METRICS" --comparison-operator GreaterThanThreshold --threshold "$PCT" \
  --evaluation-periods 1 --datapoints-to-alarm 1 --treat-missing-data notBreaching ${ACTIONS[@]+"${ACTIONS[@]}"}
info "alarm ready${ALARM_SNS_TOPIC_ARN:+ (notifies $ALARM_SNS_TOPIC_ARN)}"

# --- 3. Dashboards -----------------------------------------------------------
bold "==> 3/4 Dashboards '$DASHBOARD' and '$ENG_DASHBOARD'"
BODIES=$(REGION="$REGION" ACCOUNT="$ACCOUNT" LOG_GROUP="$LOG_GROUP" ALARM="$ALARM" PCT="$PCT" \
  MIN_TURNS="$MIN_TURNS" RT_ENV="$RT_ENV" AGENT_DIR="$ROOT/agent" python3 - <<'PY'
import json, os, sys
R, LG, NS = os.environ["REGION"], os.environ["LOG_GROUP"], "ModelRouter"
ALARM_ARN = f"arn:aws:cloudwatch:{R}:{os.environ['ACCOUNT']}:alarm:{os.environ['ALARM']}"

# Resolve tier → model label exactly as the agent does (config.py + the Runtime's env overrides).
os.environ.update({k: v for k, v in json.loads(os.environ["RT_ENV"] or "{}").items() if isinstance(v, str)})
sys.path.insert(0, os.environ["AGENT_DIR"])
import config  # noqa: E402
TIERS = config.build_tiers()
T1 = TIERS[1]["label"]
TOP = TIERS[min(config.MAX_ESCALATION_TIER, len(TIERS))]["label"]

def m(name, stat="Sum", label=None, id_=None, visible=True):
    opts = {"stat": stat}
    if label: opts["label"] = label
    if id_: opts["id"] = id_
    if not visible: opts["visible"] = False
    return [NS, name, opts]

def e(expr, label, id_, visible=True):
    opts = {"expression": expr, "label": label, "id": id_}
    if not visible: opts["visible"] = False
    return [opts]

def by_model(metric, dim):  # one series per model, discovered automatically, labeled by model name
    return e(f"SEARCH('{{{NS},{dim}}} MetricName=\"{metric}\"', 'Sum')", "", f"s{abs(hash((metric, dim))) % 10**6}")

def w(x, y, wd, h, title, metrics, view="bar", stacked=False, yaxis=None, whole_range=True, annotations=None,
      period=300):
    p = {"region": R, "title": title, "metrics": metrics, "view": view, "stacked": stacked, "period": period}
    if whole_range and view in ("bar", "singleValue", "pie"):
        p["setPeriodToTimeRange"] = True  # one value for the selected time range
    if yaxis: p["yAxis"] = yaxis
    if annotations: p["annotations"] = annotations
    return {"type": "metric", "x": x, "y": y, "width": wd, "height": h, "properties": p}

def text(y, md, h=2):
    return {"type": "text", "x": 0, "y": y, "width": 24, "height": h, "properties": {"markdown": md}}

t, cost, top = m("Turns", id_="t", visible=False), m("CostUSD", id_="c", visible=False), \
               m("CostIfTopTierUSD", id_="top", visible=False)

executive = [
    text(0, "## Model Router — executive view\nSpend, estimated savings from routing, and which models "
            f"answer requests. *Estimated savings* compares actual spend with the same answers priced at the "
            f"top tier (**{TOP}**) without routing — an estimate. Time range: top-right selector. "
            "No prompt, answer, or document content is recorded."),
    w(0, 2, 6, 4, "Requests", [m("Turns", label="Requests")], view="singleValue"),
    w(6, 2, 6, 4, "Spend (USD)", [m("CostUSD", label="Actual spend")], view="singleValue"),
    w(12, 2, 6, 4, f"Estimated savings vs. all-{TOP}",
      [e("top - c", "Saved (USD)", "sv"), e("IF(top > 0, 100*(top - c)/top, 0)", "Saved (%)", "sp"), cost, top],
      view="singleValue"),
    w(18, 2, 6, 4, f"Answered by the efficient tier ({T1})",
      [e("IF(t > 0, 100*t1/t, 0)", "% of requests", "r"), m("Tier1Resolved", id_="t1", visible=False), t],
      view="singleValue"),
    w(0, 6, 12, 7, "Requests by answering model", [by_model("Turns", "FinalModel")]),
    w(12, 6, 12, 7, "Spend by answering model (USD)", [by_model("CostUSD", "FinalModel")]),
    w(0, 13, 12, 7, "Daily spend vs. estimated cost without routing (USD)",
      [m("CostUSD", label="Actual spend"), m("CostIfTopTierUSD", label=f"Estimated all-{TOP}")],
      view="timeSeries", whole_range=False, period=86400),
    w(12, 13, 12, 7, "Average cost per request (USD)",
      [e("IF(t > 0, c/t, 0)", "Routed (actual)", "cpr"), e("IF(t > 0, top/t, 0)", f"All-{TOP} (estimate)", "cpt"),
       cost, top, t]),
    text(20, "## Operations\nRouter health. A helper failing open never fails a request, but routing stops "
             "being cost-aware — the alarm watches the classifier."),
    {"type": "alarm", "x": 0, "y": 22, "width": 6, "height": 6,
     "properties": {"title": "Alarm", "alarms": [ALARM_ARN]}},
    w(6, 22, 9, 6, "Health events (selected range)",
      [m("ClassifierFailOpen", label="Classifier fail-open"), m("JudgeFailOpen", label="Judge fail-open"),
       m("MemoryErrors", label="Memory errors"), m("BudgetCapHits", label="Per-request cost cap hits"),
       m("AttachmentRejected", label="Rejected attachments")]),
    w(15, 22, 9, 6, "Classifier fail-open % (5 min)",
      [e(f"IF(tt >= {int(os.environ['MIN_TURNS'])}, 100*ff/tt, 0)", "Fail-open %", "fr"),
       m("ClassifierFailOpen", id_="ff", visible=False), m("Turns", id_="tt", visible=False)],
      view="timeSeries", whole_range=False, yaxis={"left": {"min": 0, "max": 100}},
      annotations={"horizontal": [{"label": "Alarm threshold", "value": float(os.environ["PCT"])}]}),
    w(0, 28, 24, 6, "Response latency (ms)", [m("LatencyMs", "p50", "p50"), m("LatencyMs", "p90", "p90")],
      view="timeSeries", whole_range=False),
]

engineering = [
    text(0, "## Model Router — engineering view\nRouting internals for tuning. *Starting model* = where the "
            "classifier first sent the request; *answering model* = the model whose answer was accepted after "
            "any judge escalations. A gap means escalation: many requests starting cheap and answered higher "
            "= under-routing (paying twice); starting high = over-routing."),
    w(0, 2, 12, 7, "Requests by starting model", [by_model("Turns", "StartModel")]),
    w(12, 2, 12, 7, "Requests by answering model", [by_model("Turns", "FinalModel")]),
    w(0, 9, 12, 7, "Escalation and efficient-tier resolution (%)",
      [e("IF(t > 0, 100*esc/t, 0)", "Escalation steps per 100 requests", "er"),
       e("IF(t > 0, 100*t1/t, 0)", f"Answered by {T1} (%)", "r"),
       m("Escalations", id_="esc", visible=False), m("Tier1Resolved", id_="t1", visible=False), t],
      view="timeSeries", whole_range=False, yaxis={"left": {"min": 0}}),
    w(12, 9, 12, 7, "Judge score (when the judge ran)",
      [m("JudgeScore", "Average", "Average"), m("JudgeScore", "Minimum", "Minimum")],
      view="timeSeries", whole_range=False, yaxis={"left": {"min": 0, "max": 1}}),
    # E14: cache read/write tokens are part of Input (input = uncached + cache read + cache write).
    w(0, 16, 12, 6, "Tokens (selected range)",
      [m("InputTokens", label="Input (all)"), m("OutputTokens", label="Output"),
       m("CacheReadTokens", label="Input read from prompt cache"),
       m("CacheWriteTokens", label="Input written to prompt cache")]),
    w(12, 16, 12, 6, "Requests over time", [m("Turns", label="Requests")], view="timeSeries", whole_range=False),
    # Per-user consumption from the per-turn log records (actor_id is a log property, not a metric
    # dimension — no per-user metric cost). Users appear as their opaque sign-in id. Tokens cover every
    # model call in a turn (classifier, answer attempts, judge, document card).
    {"type": "log", "x": 0, "y": 22, "width": 24, "height": 9, "properties": {
        "region": R, "title": "Token consumption by user (selected range; evaluation traffic excluded)", "view": "table",
        "query": f"SOURCE '{LG}' | filter ispresent(Turns) and actor_id not like /^eval-/"
                 " | stats sum(InputTokens) + sum(OutputTokens) as total_tokens, sum(InputTokens) as input_tokens,"
                 " sum(OutputTokens) as output_tokens, count(*) as requests, count_distinct(session_id) as sessions,"
                 " sum(CostUSD) as cost_usd by actor_id"
                 " | sort total_tokens desc | limit 100"}},
    {"type": "log", "x": 0, "y": 31, "width": 24, "height": 8, "properties": {
        "region": R, "title": "Tokens by user over time (per hour)", "view": "timeSeries", "stacked": True,
        "query": f"SOURCE '{LG}' | filter ispresent(Turns) and actor_id not like /^eval-/"
                 " | stats sum(InputTokens) + sum(OutputTokens) as tokens by bin(1h), actor_id"}},
    {"type": "log", "x": 0, "y": 39, "width": 24, "height": 9, "properties": {
        "region": R, "title": "Recent requests (drill down by session_id / request_id)", "view": "table",
        "query": f"SOURCE '{LG}' | filter ispresent(Turns) or ispresent(AttachmentRejected)"
                 " | fields @timestamp, coalesce(client, 'hosted-ui') as client, session_id, request_id, StartModel,"
                 " FinalModel, score, doc_task, CostUSD, CostIfTopTierUSD, LatencyMs, JudgeScore, ClassifierFailOpen,"
                 " rejection_reason | sort @timestamp desc | limit 100"}},
    # E16: requests through the model endpoint carry client = "model-api" (a log property); hosted-UI
    # requests have none. Routing is the same for both; this shows where traffic comes from.
    {"type": "log", "x": 0, "y": 48, "width": 24, "height": 6, "properties": {
        "region": R, "title": "Requests by client: hosted UI vs. model endpoint (selected range; evaluation traffic excluded)",
        "view": "table",
        "query": f"SOURCE '{LG}' | filter ispresent(Turns) and actor_id not like /^eval-/"
                 " | fields coalesce(client, 'hosted-ui') as source"
                 " | stats count(*) as requests, count_distinct(actor_id) as users, sum(Escalations) as escalation_steps,"
                 " sum(InputTokens) + sum(OutputTokens) as tokens, sum(CostUSD) as cost_usd,"
                 " sum(CostIfTopTierUSD) as cost_if_top_tier_usd by source"}},
]
print(json.dumps({"start": "-PT24H", "widgets": executive}))
print(json.dumps({"start": "-PT24H", "widgets": engineering}))
PY
)
put_dashboard() {
  aws cloudwatch put-dashboard --dashboard-name "$1" --dashboard-body "$2" \
    --query 'DashboardValidationMessages' --output text | grep -v '^None$' || true
}
put_dashboard "$DASHBOARD" "$(printf '%s\n' "$BODIES" | sed -n 1p)"
put_dashboard "$ENG_DASHBOARD" "$(printf '%s\n' "$BODIES" | sed -n 2p)"
info "dashboards ready"

# --- 4. Retention ------------------------------------------------------------
bold "==> 4/4 Log retention"
if [ -n "${LOG_RETENTION_DAYS:-}" ]; then
  aws logs put-retention-policy --log-group-name "$LOG_GROUP" --retention-in-days "$LOG_RETENTION_DAYS"
  info "retention set to $LOG_RETENTION_DAYS days on $LOG_GROUP"
else
  CUR=$(aws logs describe-log-groups --log-group-name-prefix "$LOG_GROUP" --query 'logGroups[0].retentionInDays' --output text)
  info "unchanged (current: ${CUR/None/never expire}). Set LOG_RETENTION_DAYS to change it."
fi

echo
bold "==> Done"
CW="https://${REGION}.console.aws.amazon.com/cloudwatch/home?region=${REGION}#dashboards/dashboard"
info "Executive + operations: $CW/${DASHBOARD}"
info "Engineering:            $CW/${ENG_DASHBOARD}"
