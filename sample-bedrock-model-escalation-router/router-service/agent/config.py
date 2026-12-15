"""Routing configuration: the model catalog, tier assignments, and thresholds.

This is a lean, standalone router — no budgets, attribution, or governance policy.
Tiers and thresholds come from environment variables (set in the CDK stack) with
sensible defaults, so the routing behavior is tunable without code changes.
"""

from __future__ import annotations  # keep type hints importable on Python 3.9 (deploy tooling)

import os

AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1"))

# Curated Bedrock model catalog, keyed by model ID. Prices are USD per 1K tokens
# (input / output). Ordered lowest-cost → most capable. `context_window` (input + answer) and
# `max_output` (longest answer) in tokens, from the Bedrock model cards (verified 2026-12-11;
# max_output rounded up, K = 1024, so the answer room errs large). They set the model-API
# request limit (E16); never a routing input. `tool_use` / `tool_use_streaming` (E18): tool calling
# through Converse / ConverseStream, set only where a live check passed (2026-12-14,
# sandbox/e18-tool-check); absent = not usable for tool requests.
MODEL_CATALOG = {
    "us.amazon.nova-micro-v1:0": {"label": "Nova Micro", "cost_per_1k_input": 0.000035, "cost_per_1k_output": 0.00014, "context_window": 128_000, "max_output": 10_240, "tool_use": True, "tool_use_streaming": True},
    "us.amazon.nova-lite-v1:0": {"label": "Nova Lite", "cost_per_1k_input": 0.00006, "cost_per_1k_output": 0.00024, "context_window": 300_000, "max_output": 10_240, "tool_use": True, "tool_use_streaming": True},
    "us.amazon.nova-pro-v1:0": {"label": "Nova Pro", "cost_per_1k_input": 0.0008, "cost_per_1k_output": 0.0032, "context_window": 300_000, "max_output": 10_240, "tool_use": True, "tool_use_streaming": True},
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": {"label": "Claude Haiku 4.5", "cost_per_1k_input": 0.001, "cost_per_1k_output": 0.005, "context_window": 200_000, "max_output": 65_536, "tool_use": True, "tool_use_streaming": True},
    "us.meta.llama3-3-70b-instruct-v1:0": {"label": "Llama 3.3 70B", "cost_per_1k_input": 0.00072, "cost_per_1k_output": 0.00072, "context_window": 128_000, "max_output": 4_096},
    "us.meta.llama4-maverick-17b-instruct-v1:0": {"label": "Llama 4 Maverick", "cost_per_1k_input": 0.00024, "cost_per_1k_output": 0.00097, "context_window": 1_000_000, "max_output": 8_192},
    "us.mistral.pixtral-large-2502-v1:0": {"label": "Mistral Pixtral Large", "cost_per_1k_input": 0.002, "cost_per_1k_output": 0.006, "context_window": 128_000, "max_output": 16_384, "tool_use": True},
    "us.anthropic.claude-sonnet-4-6": {"label": "Claude Sonnet 4.6", "cost_per_1k_input": 0.003, "cost_per_1k_output": 0.015, "context_window": 1_000_000, "max_output": 65_536, "tool_use": True, "tool_use_streaming": True},
    "us.anthropic.claude-opus-4-8": {"label": "Claude Opus 4.8", "cost_per_1k_input": 0.015, "cost_per_1k_output": 0.075, "context_window": 1_000_000, "max_output": 131_072, "tool_use": True, "tool_use_streaming": True},
}

# --- Prompt caching (E14) ---
# Bedrock explicit prompt caching for the answer call: the prior conversation is a stable,
# growing prefix, so a cache point after it lets follow-ups re-read it from the cache.
# Never a routing input. Models absent here get no cache point (Bedrock rejects a cache
# point on a model without explicit caching support).
#   read / write: multipliers on the model's input price, for the cost shown in the UI and
#     reports only (static, like the prices above); write is per TTL.
#   ttls: TTLs the model accepts. "5m" is Bedrock's default and is sent as no ttl field —
#     models with only the 5-minute TTL reject the field.
#   max_prefix_tokens: largest cacheable prefix (Amazon Nova: 20K); a longer prefix gets no
#     cache point.
_CLAUDE_CACHE = {"read": 0.1, "write": {"5m": 1.25, "1h": 2.0}, "ttls": ("5m", "1h"), "max_prefix_tokens": None}
_NOVA_CACHE = {"read": 0.25, "write": {"5m": 1.0}, "ttls": ("5m",), "max_prefix_tokens": 20000}
PROMPT_CACHE = {
    "us.amazon.nova-micro-v1:0": _NOVA_CACHE,
    "us.amazon.nova-lite-v1:0": _NOVA_CACHE,
    "us.amazon.nova-pro-v1:0": _NOVA_CACHE,
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": _CLAUDE_CACHE,
    "us.anthropic.claude-sonnet-4-6": _CLAUDE_CACHE,
    "us.anthropic.claude-opus-4-8": _CLAUDE_CACHE,
}
# Cache lifetime: "5m" (default, Bedrock standard) or "1h" (Claude models; a model that does
# not accept 1h uses 5m). Set per deployment to match the customer's traffic pattern.
PROMPT_CACHE_TTL = os.getenv("PROMPT_CACHE_TTL", "5m")

# Tier 1 (efficient) → Tier 3 (capable). Any catalog model can fill any tier.
DEFAULT_TIER_MODELS = {
    1: os.getenv("TIER_1_MODEL", "us.amazon.nova-pro-v1:0"),
    2: os.getenv("TIER_2_MODEL", "us.anthropic.claude-sonnet-4-6"),
    3: os.getenv("TIER_3_MODEL", "us.anthropic.claude-opus-4-8"),
}


def build_tiers(tier_models: dict | None = None) -> dict:
    """Build the tier → model config, falling back to defaults for any missing tier."""
    tier_models = tier_models or {}
    tiers = {}
    for tier in (1, 2, 3):
        model_id = tier_models.get(str(tier)) or tier_models.get(tier) or DEFAULT_TIER_MODELS[tier]
        if model_id not in MODEL_CATALOG:
            model_id = DEFAULT_TIER_MODELS[tier]
        entry = MODEL_CATALOG[model_id]
        tiers[tier] = {
            "model_id": model_id,
            "label": entry["label"],
            "cost_per_1k_input": entry["cost_per_1k_input"],
            "cost_per_1k_output": entry["cost_per_1k_output"],
            "cache": PROMPT_CACHE.get(model_id),
        }
    return tiers


MODEL_TIERS = build_tiers()

# Lightweight helper model for the classify + judge steps (not for answering).
HELPER_MODEL_ID = os.getenv("HELPER_MODEL_ID", "us.amazon.nova-micro-v1:0")

# --- Routing knobs ---
# Judge acceptance bar: escalate when the judge scores an answer below this.
CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.7"))
# Highest tier escalation may reach.
MAX_ESCALATION_TIER = int(os.getenv("MAX_ESCALATION_TIER", "3"))
# Per-request cost circuit breaker (USD) — halts escalation if a single request
# gets expensive. A safety rail, not a governance/budget system.
PER_REQUEST_BUDGET_CAP = float(os.getenv("PER_REQUEST_BUDGET_CAP", "1.00"))
# Tier the router starts on if the classifier fails (fail-open). Mid tier by
# default so a classifier outage doesn't push all traffic to the frontier model.
# (Difficulty cut-points live in prompts/capability_classifier.py: TIER1_MAX_SCORE,
# TIER2_MAX_SCORE env vars.)
FAILOPEN_TIER = int(os.getenv("FAILOPEN_TIER", "2"))
# Prompts scoring at or below this (0-10 difficulty) are accepted on their starting
# tier without a judge call — nothing meaningful to grade, nothing worth escalating.
TRIVIAL_MAX_SCORE = int(os.getenv("TRIVIAL_MAX_SCORE", "1"))

# --- AgentCore Memory (session conversation context) ---
# The Memory resource id. Unset → the router runs stateless (single-turn), exactly
# as before Memory existed. Set at deploy time after creating the Memory resource.
AGENTCORE_MEMORY_ID = os.getenv("AGENTCORE_MEMORY_ID")
# Fallback actor (user) id when the caller doesn't supply one.
DEFAULT_ACTOR_ID = os.getenv("DEFAULT_ACTOR_ID", "default")
# How many prior conversation turns to pull into context on each turn.
HISTORY_MAX_TURNS = int(os.getenv("HISTORY_MAX_TURNS", "10"))
# E15 compaction: when the window reaches HISTORY_MAX_TURNS, the oldest this-many turns are folded
# into the session summary (after the turn, off the request path). Between folds the window only
# grows, so the prompt's start stays the same (prompt caching).
COMPACTION_FOLD_TURNS = int(os.getenv("COMPACTION_FOLD_TURNS", "5"))
SUMMARY_MAX_CHARS = int(os.getenv("SUMMARY_MAX_CHARS", "2000"))   # ~500 tokens (D-E15-3)

# --- Attachments (E9: file / document input) ---
# Primary limit: total extracted tokens per turn across all files. Sized to fit the
# smallest context window in the catalog (128K) alongside history, prompt, and output.
ATTACHMENT_MAX_TOKENS = int(os.getenv("ATTACHMENT_MAX_TOKENS", "50000"))
# Total raw bytes per turn across all files — a parse-safety rail, not the product limit.
ATTACHMENT_MAX_TOTAL_BYTES = int(os.getenv("ATTACHMENT_MAX_TOTAL_BYTES", str(10 * 1024 * 1024)))
