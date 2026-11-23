"""Per-turn routing telemetry (E11) — one CloudWatch Embedded Metric Format (EMF) line per turn.

The agent prints one JSON line per turn to stdout; the Runtime ships stdout to CloudWatch
Logs, and CloudWatch extracts the metrics declared in the line's `_aws` block. No AWS API
calls in the request path, and nothing here can fail or slow a turn (fail-silent).

The record never contains prompt, answer, document text, or file names. `actor_id` and
`session_id` are log properties for drill-down (Logs Insights), not metric dimensions.

Metrics (namespace ModelRouter) are kept few to bound CloudWatch cost:
  - all metrics without dimensions (service-wide aggregates);
  - `Turns` and `CostUSD` also by `FinalModel` (the model that answered), and `Turns` by
    `StartModel` (where the classifier first sent the request). Model names, not tier
    numbers, so charts stay correct when a tier is reassigned to another model.
  - `CostIfTopTierUSD`: the same final-answer tokens priced at the top tier — the
    "always use the most capable model" baseline used for estimated savings.
"""

from __future__ import annotations

import json
import time

NAMESPACE = "ModelRouter"

# (record key → metric name, unit). A metric is emitted only when its key is present.
_METRICS = (
    ("turns", "Turns", "Count"),
    ("tier1_resolved", "Tier1Resolved", "Count"),
    ("escalations", "Escalations", "Count"),
    ("cost_usd", "CostUSD", "None"),
    ("cost_if_top_usd", "CostIfTopTierUSD", "None"),
    ("input_tokens", "InputTokens", "Count"),
    ("output_tokens", "OutputTokens", "Count"),
    ("cache_read_tokens", "CacheReadTokens", "Count"),    # E14: part of InputTokens
    ("cache_write_tokens", "CacheWriteTokens", "Count"),  # E14: part of InputTokens
    ("compactions", "Compactions", "Count"),                 # E15: session summary folds (after a turn)
    ("compaction_failures", "CompactionFailures", "Count"),
    ("latency_ms", "LatencyMs", "Milliseconds"),
    ("judge_score", "JudgeScore", "None"),
    ("classifier_failopen", "ClassifierFailOpen", "Count"),
    ("judge_failopen", "JudgeFailOpen", "Count"),
    ("memory_errors", "MemoryErrors", "Count"),
    ("budget_cap_hit", "BudgetCapHits", "Count"),
    ("attachment_turn", "AttachmentTurns", "Count"),
    ("attachment_rejected", "AttachmentRejected", "Count"),
)


def build(record: dict) -> dict:
    """Turn a turn record into an EMF document (pure; used by emit and by tests)."""
    r = dict(record)
    out = {}
    metrics = []
    for key, name, unit in _METRICS:
        if r.get(key) is not None:
            out[name] = r.pop(key)
            metrics.append({"Name": name, "Unit": unit})
    directives = [{"Namespace": NAMESPACE, "Dimensions": [[]], "Metrics": metrics}]
    # Model mix — only on routed turns (a rejected attachment turn has no model).
    if r.get("final_model"):
        out["FinalModel"] = r.pop("final_model")
        directives.append({"Namespace": NAMESPACE, "Dimensions": [["FinalModel"]],
                           "Metrics": [{"Name": "Turns", "Unit": "Count"}, {"Name": "CostUSD", "Unit": "None"}]})
    if r.get("start_model"):
        out["StartModel"] = r.pop("start_model")
        directives.append({"Namespace": NAMESPACE, "Dimensions": [["StartModel"]],
                           "Metrics": [{"Name": "Turns", "Unit": "Count"}]})
    out.update(r)  # remaining fields are plain log properties (request_id, session_id, …)
    out["_aws"] = {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": directives}
    return out


def emit(record: dict) -> None:
    """Print one EMF line for this turn. Never raises."""
    try:
        print(json.dumps(build(record), default=str, separators=(",", ":")), flush=True)
    except Exception as e:
        print(f"[telemetry] emit failed (ignored): {e}")
