"""Lambda handler for the Model Escalation Router — powered by Strands Agents SDK."""

import json
import os
import time
import re
import uuid
import boto3

from strands import Agent
from strands.models.bedrock import BedrockModel

from config import (
    MODEL_TIERS,
    MODEL_CATALOG,
    build_tiers,
    CONFIDENCE_THRESHOLD,
    MAX_ESCALATION_TIER,
    PER_REQUEST_BUDGET_CAP,
)

dynamodb = boto3.resource("dynamodb")
table_name = os.environ.get("REQUESTS_TABLE", "EscalationRouterRequests")
table = dynamodb.Table(table_name)

# Central governance policy table (read-only from here). One item: policy_id="active".
POLICY_TABLE = os.environ.get("POLICY_TABLE", "")
policy_table = dynamodb.Table(POLICY_TABLE) if POLICY_TABLE else None

# A cheap, fast model used for the "classify" and "judge" steps (not for answering).
HELPER_MODEL_ID = os.environ.get("HELPER_MODEL_ID", "us.amazon.nova-micro-v1:0")


def load_active_policy() -> dict:
    """Load the admin-set governance policy. Falls back to defaults if none saved.

    This is the ONLY source of routing config — callers cannot override it.
    """
    if not policy_table:
        return {}
    try:
        resp = policy_table.get_item(Key={"policy_id": "active"})
        return resp.get("Item", {}) or {}
    except Exception as e:
        print(f"Policy load failed, using defaults: {e}")
        return {}

ANSWER_SYSTEM_PROMPT = "You are a helpful assistant. Answer the user's question clearly and completely."

# --- Step 1: upfront complexity classifier (predict the starting tier) ---
CLASSIFIER_SYSTEM_PROMPT = """You are a prompt-complexity classifier for a model router.
Read the user's prompt and judge how capable a model it needs. Respond with ONLY one word:

EASY    — simple facts, definitions, short lookups, greetings, basic formatting
MEDIUM  — summaries, standard analysis, explanations, everyday code, comparisons
HARD    — deep reasoning, nuanced trade-offs, expert domains, complex multi-step code,
          synthesis requiring citations or careful judgment

Output exactly one of: EASY, MEDIUM, HARD. No other text."""

# The classifier makes a COARSE call: start cheap (Tier 1) or skip to the flagship
# (Tier 3). The mid tier is reached by judge-driven escalation, not prediction —
# so EASY and MEDIUM both start at Tier 1 and escalate to Tier 2 if the judge
# rates Tier 1's answer too low. HARD skips straight to Tier 3.
_TIER_FROM_LABEL = {"EASY": 1, "MEDIUM": 1, "HARD": 3}

# --- Step 3: LLM-as-judge (grade the answer, independent of the model that wrote it) ---
JUDGE_SYSTEM_PROMPT = """You are a strict quality judge for AI answers. You did NOT write the answer.
Given a user prompt and a candidate answer, rate how well the answer addresses the prompt:
completeness, accuracy, and depth relative to what the prompt demands.

Respond with ONLY a number between 0.00 and 1.00 (e.g. 0.83):
- 0.90-1.00: excellent — complete, accurate, appropriately deep
- 0.70-0.89: good — solid but may miss nuance or depth
- 0.50-0.69: weak — partial, shallow, or likely needs a stronger model
- below 0.50: poor — incomplete, evasive, or wrong

Output only the number."""


def _extract_score(text: str) -> float:
    match = re.search(r"(\d+(?:\.\d+)?)", text)
    if match:
        try:
            val = float(match.group(1))
            return val / 100 if val > 1 else val
        except ValueError:
            pass
    return 0.5


def classify_complexity(prompt: str) -> dict:
    """Ask a cheap model how hard the prompt is → recommended starting tier."""
    model = BedrockModel(model_id=HELPER_MODEL_ID)
    agent = Agent(model=model, system_prompt=CLASSIFIER_SYSTEM_PROMPT)
    result = agent(prompt)
    label = str(result).strip().upper()
    label = next((k for k in _TIER_FROM_LABEL if k in label), "EASY")
    usage = result.metrics.accumulated_usage if result.metrics else {}
    return {
        "label": label,
        "starting_tier": _TIER_FROM_LABEL[label],
        "input_tokens": usage.get("inputTokens", 0),
        "output_tokens": usage.get("outputTokens", 0),
    }


def judge_response(prompt: str, answer: str) -> dict:
    """Ask a cheap, independent model to score the answer's quality (0-1)."""
    model = BedrockModel(model_id=HELPER_MODEL_ID)
    agent = Agent(model=model, system_prompt=JUDGE_SYSTEM_PROMPT)
    result = agent(f"USER PROMPT:\n{prompt}\n\nCANDIDATE ANSWER:\n{answer}")
    score = _extract_score(str(result))
    usage = result.metrics.accumulated_usage if result.metrics else {}
    return {
        "score": score,
        "input_tokens": usage.get("inputTokens", 0),
        "output_tokens": usage.get("outputTokens", 0),
    }


def estimate_cost(input_tokens: int, output_tokens: int, tier_config: dict) -> float:
    input_cost = (input_tokens / 1000) * tier_config["cost_per_1k_input"]
    output_cost = (output_tokens / 1000) * tier_config["cost_per_1k_output"]
    return input_cost + output_cost


def call_model(prompt: str, model_id: str) -> dict:
    model = BedrockModel(model_id=model_id)
    agent = Agent(model=model, system_prompt=ANSWER_SYSTEM_PROMPT)

    result = agent(prompt)
    response_text = str(result)

    usage = result.metrics.accumulated_usage if result.metrics else {}
    input_tokens = usage.get("inputTokens", 0)
    output_tokens = usage.get("outputTokens", 0)

    return {
        "text": response_text,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def route_prompt(prompt: str, confidence_threshold: float, max_tier: int, budget_cap: float,
                 start_tier: int = None, tiers: dict = None) -> dict:
    """Hybrid router: classify difficulty up front, generate, then judge the answer.

    Step 1 (classify): a cheap model predicts the starting tier from the prompt.
    Step 2 (answer):    the chosen tier's model generates a response.
    Step 3 (judge):     a separate cheap model scores the answer; escalate if low.
    A budget cap halts escalation at any point.
    """
    start_time = time.time()
    tiers = tiers or MODEL_TIERS
    ceiling = min(max_tier, len(tiers))

    escalation_path = []
    confidence_scores = []   # kept for API/dashboard compatibility; now holds judge scores
    total_cost = 0.0
    total_input_tokens = 0
    total_output_tokens = 0
    clean_response = ""

    # --- Step 1: classify complexity → starting tier (skipped if caller forces one) ---
    if start_tier:
        current_tier = start_tier
        classification = {"category": "override", "starting_tier": start_tier,
                          "reason": f"Forced to tier {start_tier}"}
    else:
        cls = classify_complexity(prompt)
        current_tier = min(cls["starting_tier"], ceiling)
        # helper (Nova Micro) cost counts toward the request
        total_input_tokens += cls["input_tokens"]
        total_output_tokens += cls["output_tokens"]
        total_cost += estimate_cost(cls["input_tokens"], cls["output_tokens"], MODEL_CATALOG.get(HELPER_MODEL_ID, tiers[1]))
        classification = {
            "category": cls["label"].lower(),
            "starting_tier": cls["starting_tier"],
            "reason": f"Classifier rated prompt {cls['label']} → start at Tier {cls['starting_tier']}",
        }

    last_tier_config = tiers[current_tier]
    budget_exceeded = False

    # --- Steps 2 & 3: generate, judge, escalate ---
    while current_tier <= ceiling:
        tier_config = tiers[current_tier]
        last_tier_config = tier_config
        escalation_path.append(tier_config["label"])

        result = call_model(prompt, tier_config["model_id"])
        total_input_tokens += result["input_tokens"]
        total_output_tokens += result["output_tokens"]
        total_cost += estimate_cost(result["input_tokens"], result["output_tokens"], tier_config)
        clean_response = result["text"]

        # Judge the answer with an independent cheap model
        verdict = judge_response(prompt, clean_response)
        total_input_tokens += verdict["input_tokens"]
        total_output_tokens += verdict["output_tokens"]
        total_cost += estimate_cost(verdict["input_tokens"], verdict["output_tokens"], MODEL_CATALOG.get(HELPER_MODEL_ID, tiers[1]))
        confidence_scores.append(verdict["score"])

        if verdict["score"] >= confidence_threshold:
            break
        if total_cost >= budget_cap:
            budget_exceeded = True
            break
        if current_tier >= ceiling:
            break
        current_tier += 1

    return {
        "response": clean_response,
        "final_tier": min(current_tier, ceiling),
        "final_model": last_tier_config["label"],
        "escalation_path": escalation_path,
        "confidence_scores": confidence_scores,
        "tokens_used": {
            "input": total_input_tokens,
            "output": total_output_tokens,
            "total": total_input_tokens + total_output_tokens,
        },
        "total_cost_estimate": total_cost,
        "classification": classification,
        "latency_seconds": time.time() - start_time,
        "budget_exceeded": budget_exceeded,
    }


def save_to_dynamo(request_id: str, prompt: str, result: dict, username: str = "unknown"):
    try:
        table.put_item(
            Item={
                "request_id": request_id,
                "timestamp": int(time.time()),
                "username": username,
                "prompt": prompt[:500],
                "classification": result["classification"]["category"],
                "final_tier": result["final_tier"],
                "final_model": result["final_model"],
                "escalation_path": result["escalation_path"],
                "confidence_scores": [str(c) for c in result["confidence_scores"]],
                "total_tokens": result["tokens_used"]["total"],
                "total_cost": str(round(result["total_cost_estimate"], 6)),
                "latency_seconds": str(round(result["latency_seconds"], 2)),
                "budget_exceeded": result["budget_exceeded"],
            }
        )
    except Exception as e:
        print(f"DynamoDB write failed: {e}")


def handler(event, context):
    try:
        body = json.loads(event.get("body", "{}"))
    except json.JSONDecodeError:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": "Invalid JSON"}),
        }

    prompt = body.get("prompt")
    if not prompt:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": "Missing 'prompt' field"}),
        }

    username = body.get("username", "unknown")

    # --- Governance: the ACTIVE admin policy is the single source of routing config.
    # Caller-supplied models / threshold / budget in the request body are IGNORED.
    # Callers cannot bypass what the admin set. ---
    policy = load_active_policy()
    tiers = build_tiers(policy.get("tier_models"))
    confidence_threshold = float(policy["confidence_threshold"]) if "confidence_threshold" in policy else CONFIDENCE_THRESHOLD
    max_tier = int(policy["max_tier"]) if "max_tier" in policy else MAX_ESCALATION_TIER
    budget_cap = float(policy["budget_cap"]) if "budget_cap" in policy else PER_REQUEST_BUDGET_CAP

    # override_tier is honored ONLY for the admin test-bench (explicitly opted in
    # server-side via allow_override), never for ordinary callers.
    override_tier = body.get("override_tier") if body.get("allow_override") else None

    if override_tier and override_tier in tiers:
        result = route_prompt(prompt, confidence_threshold=0.0, max_tier=override_tier,
                              budget_cap=budget_cap, start_tier=override_tier, tiers=tiers)
        result["user_override"] = True
        result["override_tier"] = override_tier
    else:
        result = route_prompt(prompt, confidence_threshold, max_tier, budget_cap, tiers=tiers)
        result["user_override"] = False

    # Surface the policy that was applied (for transparency in the UI).
    result["policy_applied"] = {
        "tier_models": {str(t): tiers[t]["label"] for t in tiers},
        "confidence_threshold": confidence_threshold,
        "budget_cap": budget_cap,
        "max_tier": max_tier,
    }

    request_id = str(uuid.uuid4())
    save_to_dynamo(request_id, prompt, result, username)

    result["request_id"] = request_id

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(result),
    }
