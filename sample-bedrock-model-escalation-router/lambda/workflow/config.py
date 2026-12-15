import os

AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1"))

MODEL_TIERS = {
    1: {
        "model_id": "us.amazon.nova-pro-v1:0",
        "label": "Nova Pro",
        "cost_per_1k_input": 0.0008,
        "cost_per_1k_output": 0.0032,
    },
    2: {
        "model_id": "us.anthropic.claude-sonnet-4-6",
        "label": "Claude Sonnet 4.6",
        "cost_per_1k_input": 0.003,
        "cost_per_1k_output": 0.015,
    },
    3: {
        "model_id": "us.anthropic.claude-opus-4-8",
        "label": "Claude Opus 4.8",
        "cost_per_1k_input": 0.005,
        "cost_per_1k_output": 0.025,
    },
}

CONFIDENCE_THRESHOLD = float(os.getenv("CONFIDENCE_THRESHOLD", "0.7"))
