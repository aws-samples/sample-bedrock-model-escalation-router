# Project Status vs. Spec

This document tracks what's been built versus the original requirements in `Token_cost_spec.md`.

## Component 1: Model Escalation Router (P0) — COMPLETE

| ID | Requirement | Status | Notes |
|----|-------------|--------|-------|
| MER-1 | Classify prompts by complexity | Done | `lambda/router/classifier.py` — rule-based (simple QA, reasoning, code, summarization) |
| MER-2 | Route to Tier 1 by default | Done | Always starts at Nova Pro |
| MER-3 | Evaluate quality via confidence scoring | Done | LLM self-assessment `[CONFIDENCE: 0.XX]` |
| MER-4 | Escalate to Tier 2 if below threshold | Done | Configurable threshold (default 0.7) |
| MER-5 | Escalate to Tier 3 if Tier 2 fails | Done | |
| MER-6 | Per-request budget caps / circuit breaker | Done | Halts escalation if cost exceeds cap |
| MER-7 | User-initiated escalation override with logging | Done | `override_tier` param skips classification |
| MER-8 | Record tier, confidence, path, tokens, cost | Done | Logged to DynamoDB per request |

## Component 2: Agentic Cost Controls (P1) — MOSTLY COMPLETE

| ID | Requirement | Status | Notes |
|----|-------------|--------|-------|
| ACC-1 | Per-workflow token budgets | Done | `workflow_budget` param enforced |
| ACC-2 | Cost checkpoints between steps | Done | Checks after every step |
| ACC-3 | Halt workflow if budget exceeded | Done | Returns `halted: true` with reason |
| ACC-4 | Human-in-the-loop approval gates | **NOT STARTED** | Needs async/webhook support |
| ACC-5 | Complete audit trail per step | Done | Per-step: model, tokens, cost, latency, response |
| ACC-6 | Apply tier routing to each workflow step | Done | Each step goes through full escalation logic |

## Design Guidance Alignment

| Spec Guidance | Status | Notes |
|---------------|--------|-------|
| Strands Agents SDK | Done | All Bedrock calls go through Strands `Agent` + `BedrockModel` |
| Amazon Bedrock (Nova, Claude family) | Done | Tier 1: Nova Pro, Tier 2: Sonnet 4.6, Tier 3: Opus 4.8 |
| Strands Graphs for workflow orchestration | **NOT DONE** | Using a Python loop instead — functionally equivalent but not using the Graphs primitive |
| Bedrock Guardrails integration | **NOT DONE** | Guardrail IDs exist in `.env` from prior work but not wired into the router |
| Lambda + DynamoDB + CloudWatch | Partial | Lambda + DynamoDB done. No CloudWatch custom metrics yet |

## Demo Scenarios from Spec

| Scenario | Status | Notes |
|----------|--------|-------|
| Single request with escalation (Nova Pro → Sonnet → Opus) | Working | Tested locally, full metadata returned |
| Multi-step FOIA workflow with budget controls | Working | 4-step demo completes with per-step cost tracking |

## Success Criteria from Spec

| Metric | Target | Current Status |
|--------|--------|----------------|
| Cost reduction (Tier 1 resolution) | ≥60% | Achievable — simple prompts resolve at Tier 1 with confidence 0.85-1.0 |
| Budget compliance | 100% workflows within budget | Done — halts on overrun |
| Latency (Tier 1) | < 2s | ~0.6s observed |
| Latency (Escalated) | < 8s end-to-end | ~20s for full 3-tier escalation (Bedrock latency) |
| Visibility | Real-time dashboards | Streamlit dashboard built, needs deployment |
| Auditability | Full trail queryable < 1 min | DynamoDB stores all requests; dashboard queries it |

## Architecture

```
Streamlit Dashboard (local or EC2)
        │
        ├── POST /router    → Lambda: EscalationRouter
        │                         → Strands Agent → Bedrock (Tier 1/2/3)
        │                         → DynamoDB: EscalationRouterRequests
        │
        └── POST /workflow  → Lambda: EscalationRouterWorkflow
                                  → Strands Agent → Bedrock (per step)
                                  → DynamoDB: EscalationRouterWorkflows
```

## What's Deployed

- **CDK Stack** (`infra/`): Defines 2 Lambdas, 2 DynamoDB tables, 2 Function URLs
- **NOT YET DEPLOYED** to AWS — tested locally via Flask server (`local_server.py`)

## Remaining Work

### Must-Have for Demo
- [ ] Deploy CDK stack to AWS (`cdk deploy`)
- [ ] Test Streamlit against live Lambda endpoints
- [ ] Verify DynamoDB logging works end-to-end

### Should-Have
- [ ] Strands Graphs instead of plain loop for workflow orchestration
- [ ] Bedrock Guardrails integration (denied-topic policies, content filters)
- [ ] CloudWatch custom metrics for real-time monitoring

### Nice-to-Have
- [ ] ACC-4: Human-in-the-loop approval gates (async approval before high-cost steps)
- [ ] Host Streamlit on EC2/Fargate so others can access the demo
- [ ] Prompt classifier upgrade (LLM-based instead of regex rules)
- [ ] ROI calculator in the dashboard (before/after cost comparison)
