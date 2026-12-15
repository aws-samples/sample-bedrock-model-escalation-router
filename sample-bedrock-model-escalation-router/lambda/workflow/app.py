"""Lambda handler for Agentic Workflow with Cost Controls (P1).

Runs a multi-step workflow where each step goes through the model escalation router.
Enforces per-workflow and per-step budget caps, halts if exceeded.
"""

import json
import os
import re
import time
import uuid
import boto3

from strands import Agent
from strands.models.bedrock import BedrockModel

from config import MODEL_TIERS, CONFIDENCE_THRESHOLD

dynamodb = boto3.resource("dynamodb")
table_name = os.environ.get("WORKFLOWS_TABLE", "EscalationRouterWorkflows")
table = dynamodb.Table(table_name)

CONFIDENCE_SYSTEM_PROMPT = """You are a helpful assistant. After answering the user's question, you MUST end your response with a confidence self-assessment on a new line in exactly this format:

[CONFIDENCE: 0.XX]

Where 0.XX is a number between 0.00 and 1.00 indicating how confident you are in the quality and completeness of your answer.
- 0.9-1.0: Highly confident, factual, complete answer
- 0.7-0.89: Good answer but may miss nuance
- 0.5-0.69: Uncertain, may need a more capable model
- Below 0.5: Low confidence, likely needs escalation"""


def extract_confidence(text: str) -> float:
    match = re.search(r"\[CONFIDENCE:\s*([\d.]+)\]", text)
    if match:
        try:
            return float(match.group(1))
        except ValueError:
            pass
    return 0.5


def strip_confidence_tag(text: str) -> str:
    return re.sub(r"\n?\[CONFIDENCE:\s*[\d.]+\]", "", text).strip()


def estimate_cost(input_tokens: int, output_tokens: int, tier: int) -> float:
    tier_config = MODEL_TIERS[tier]
    input_cost = (input_tokens / 1000) * tier_config["cost_per_1k_input"]
    output_cost = (output_tokens / 1000) * tier_config["cost_per_1k_output"]
    return input_cost + output_cost


def call_model(prompt: str, model_id: str) -> dict:
    model = BedrockModel(model_id=model_id)
    agent = Agent(model=model, system_prompt=CONFIDENCE_SYSTEM_PROMPT)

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


def route_step(prompt: str, confidence_threshold: float, max_tier: int, step_budget: float) -> dict:
    """Route a single workflow step through model tiers with its own budget."""
    escalation_path = []
    confidence_scores = []
    step_cost = 0.0
    step_input_tokens = 0
    step_output_tokens = 0
    clean_response = ""
    current_tier = 1

    while current_tier <= min(max_tier, len(MODEL_TIERS)):
        tier_config = MODEL_TIERS[current_tier]
        escalation_path.append(tier_config["label"])

        result = call_model(prompt, tier_config["model_id"])

        step_input_tokens += result["input_tokens"]
        step_output_tokens += result["output_tokens"]

        tier_cost = estimate_cost(result["input_tokens"], result["output_tokens"], current_tier)
        step_cost += tier_cost

        confidence = extract_confidence(result["text"])
        confidence_scores.append(confidence)
        clean_response = strip_confidence_tag(result["text"])

        if confidence >= confidence_threshold:
            break

        if step_cost >= step_budget:
            break

        current_tier += 1

    return {
        "response": clean_response,
        "final_tier": min(current_tier, len(MODEL_TIERS)),
        "final_model": MODEL_TIERS[min(current_tier, len(MODEL_TIERS))]["label"],
        "escalation_path": escalation_path,
        "confidence_scores": confidence_scores,
        "tokens_used": {
            "input": step_input_tokens,
            "output": step_output_tokens,
            "total": step_input_tokens + step_output_tokens,
        },
        "step_cost": step_cost,
    }


def run_workflow(task: str, steps: list, workflow_budget: float, step_budget: float, max_tier: int) -> dict:
    """Execute a multi-step workflow with cost controls.

    Args:
        task: The overall task description
        steps: List of step definitions, each with 'name' and 'prompt'
        workflow_budget: Total budget for the entire workflow (USD)
        step_budget: Max budget per individual step (USD)
        max_tier: Maximum model tier allowed
    """
    start_time = time.time()
    cumulative_cost = 0.0
    step_results = []
    halted = False
    halt_reason = None

    for i, step in enumerate(steps):
        remaining_budget = workflow_budget - cumulative_cost
        effective_step_budget = min(step_budget, remaining_budget)

        if remaining_budget <= 0:
            halted = True
            halt_reason = f"Workflow budget (${workflow_budget:.2f}) exceeded after step {i}"
            break

        step_start = time.time()
        result = route_step(
            prompt=step["prompt"],
            confidence_threshold=CONFIDENCE_THRESHOLD,
            max_tier=max_tier,
            step_budget=effective_step_budget,
        )
        step_latency = time.time() - step_start

        cumulative_cost += result["step_cost"]

        step_record = {
            "step_number": i + 1,
            "step_name": step["name"],
            "response": result["response"],
            "final_model": result["final_model"],
            "final_tier": result["final_tier"],
            "escalation_path": result["escalation_path"],
            "confidence_scores": result["confidence_scores"],
            "tokens_used": result["tokens_used"],
            "step_cost": result["step_cost"],
            "cumulative_cost": cumulative_cost,
            "budget_remaining": workflow_budget - cumulative_cost,
            "latency_seconds": round(step_latency, 2),
        }
        step_results.append(step_record)

        if cumulative_cost >= workflow_budget:
            halted = True
            halt_reason = f"Workflow budget (${workflow_budget:.2f}) exceeded at step {i + 1}"
            break

    return {
        "task": task,
        "workflow_budget": workflow_budget,
        "total_cost": cumulative_cost,
        "steps_completed": len(step_results),
        "steps_total": len(steps),
        "step_results": step_results,
        "halted": halted,
        "halt_reason": halt_reason,
        "latency_seconds": time.time() - start_time,
    }


def save_to_dynamo(workflow_id: str, result: dict):
    try:
        table.put_item(
            Item={
                "workflow_id": workflow_id,
                "timestamp": int(time.time()),
                "task": result["task"][:500],
                "workflow_budget": str(result["workflow_budget"]),
                "total_cost": str(round(result["total_cost"], 6)),
                "steps_completed": result["steps_completed"],
                "steps_total": result["steps_total"],
                "halted": result["halted"],
                "halt_reason": result.get("halt_reason") or "N/A",
                "latency_seconds": str(round(result["latency_seconds"], 2)),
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

    task = body.get("task")
    steps = body.get("steps")
    if not task or not steps:
        return {
            "statusCode": 400,
            "body": json.dumps({"error": "Missing 'task' and/or 'steps' fields"}),
        }

    workflow_budget = body.get("workflow_budget", 0.50)
    step_budget = body.get("step_budget", 0.25)
    max_tier = body.get("max_tier", 3)

    result = run_workflow(task, steps, workflow_budget, step_budget, max_tier)

    workflow_id = str(uuid.uuid4())
    save_to_dynamo(workflow_id, result)

    result["workflow_id"] = workflow_id

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(result),
    }
