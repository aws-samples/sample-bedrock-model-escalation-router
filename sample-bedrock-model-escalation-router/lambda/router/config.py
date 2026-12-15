import os

AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1"))

# Curated catalog of Bedrock models the router can use, keyed by model ID.
# Prices are USD per 1K tokens (input / output). Ordered cheapest → most capable.
MODEL_CATALOG = {
    "us.amazon.nova-micro-v1:0": {
        "label": "Nova Micro",
        "cost_per_1k_input": 0.000035,
        "cost_per_1k_output": 0.00014,
    },
    "us.amazon.nova-lite-v1:0": {
        "label": "Nova Lite",
        "cost_per_1k_input": 0.00006,
        "cost_per_1k_output": 0.00024,
    },
    "us.amazon.nova-pro-v1:0": {
        "label": "Nova Pro",
        "cost_per_1k_input": 0.0008,
        "cost_per_1k_output": 0.0032,
    },
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": {
        "label": "Claude Haiku 4.5",
        "cost_per_1k_input": 0.001,
        "cost_per_1k_output": 0.005,
    },
    "us.meta.llama3-3-70b-instruct-v1:0": {
        "label": "Llama 3.3 70B",
        "cost_per_1k_input": 0.00072,
        "cost_per_1k_output": 0.00072,
    },
    "us.meta.llama4-maverick-17b-instruct-v1:0": {
        "label": "Llama 4 Maverick",
        "cost_per_1k_input": 0.00024,
        "cost_per_1k_output": 0.00097,
    },
    "us.mistral.pixtral-large-2502-v1:0": {
        "label": "Mistral Pixtral Large",
        "cost_per_1k_input": 0.002,
        "cost_per_1k_output": 0.006,
    },
    "us.anthropic.claude-sonnet-4-6": {
        "label": "Claude Sonnet 4.6",
        "cost_per_1k_input": 0.003,
        "cost_per_1k_output": 0.015,
    },
    "us.anthropic.claude-opus-4-8": {
        "label": "Claude Opus 4.8",
        "cost_per_1k_input": 0.005,
        "cost_per_1k_output": 0.025,
    },
}

# Default tier assignments (used when the request doesn't specify models).
DEFAULT_TIER_MODELS = {
    1: "us.amazon.nova-pro-v1:0",
    2: "us.anthropic.claude-sonnet-4-6",
    3: "us.anthropic.claude-opus-4-8",
}


def build_tiers(tier_models: dict | None = None) -> dict:
    """Build the MODEL_TIERS structure from a {tier: model_id} mapping.

    Falls back to DEFAULT_TIER_MODELS for any tier not provided.
    """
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
        }
    return tiers


# Default tier config (backwards-compatible with existing imports).
MODEL_TIERS = build_tiers()

CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.7"))
MAX_ESCALATION_TIER = int(os.getenv("MAX_ESCALATION_TIER", "3"))
PER_REQUEST_BUDGET_CAP = float(os.getenv("PER_REQUEST_BUDGET_CAP", "1.00"))
