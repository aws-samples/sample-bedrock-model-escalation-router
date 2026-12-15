# Cost-Aware Model Escalation Router on Amazon Bedrock AgentCore

Routes prompts to the cheapest AI model first and escalates only when quality is insufficient. Targets **60%+ Tier 1 resolution** with zero budget overruns.

**The problem:** Enterprise AI budgets are getting blown. Uber burned their 2026 budget by April. One org got a $500M Claude bill. Blunt user caps (Uber-style) kill productivity.

**The solution:** Smart tiered routing + budget guardrails. Same-quality answers, 60-90% less spend.

## Documentation

- **[ENTERPRISE_USE_CASES.md](ENTERPRISE_USE_CASES.md)** — Real-world scenarios (FOIA, banking, healthcare, legal, code review) with cost projections
- **[PRODUCTION.md](PRODUCTION.md)** — Path to production, Well-Architected assessment, and how apps integrate vs. how admins use the dashboard
- **[FAQ.md](FAQ.md)** — Common questions (cost, confidence, production, scale, security)
- **[STATUS.md](STATUS.md)** — Project status vs original spec
- **[Token_cost_spec.md](Token_cost_spec.md)** — Full requirements spec

## Architecture

Clean top-down layers — each layer talks only to the one below it. The detailed
routing loop (classify → answer → judge → escalate) is in the **Request Flow**
sequence diagram below.

Two kinds of user, one governed engine. **Chat users** ask questions; **admins**
set the policy everyone inherits. The detailed routing loop (classify → answer →
judge → escalate) is in the **Request Flow** sequence diagram below.

```mermaid
flowchart TB
    ChatUser(["Chat User<br/>asks questions"])
    Admin(["Admin<br/>sets the policy"])

    subgraph EDGE["Edge & Access"]
        direction LR
        CF["CloudFront · HTTPS"]
        Cognito["Cognito login<br/>routes by group"]
    end

    subgraph APP["Dashboard — ECS Fargate (behind ALB)"]
        direction LR
        ChatUI["Chat experience<br/>(viewers group)"]
        AdminUI["Management console<br/>(admins group)"]
    end

    Router["Router Lambda<br/>classify → answer → judge"]

    subgraph MODELS["Amazon Bedrock"]
        direction LR
        Helpers["Nova Micro<br/>classifier + judge"]
        Tiers["Tier models<br/>Nova Pro · Sonnet 4.6 · Opus 4.8"]
    end

    subgraph DATA["DynamoDB"]
        direction LR
        Policy[("Policy<br/>active governance")]
        Audit[("Audit log<br/>every request")]
    end

    ChatUser --> CF
    Admin --> CF
    CF --> Cognito
    Cognito -->|viewer| ChatUI
    Cognito -->|admin| AdminUI

    ChatUI -->|prompt only| Router
    AdminUI -->|set models / budget| Policy
    Router -->|reads & enforces policy| Policy
    Router --> MODELS
    Router --> Audit
    AdminUI -.views metrics.-> Audit

    classDef edge fill:#7d3c98,stroke:#4a235a,color:#ffffff
    classDef chat fill:#0071e3,stroke:#0d4f8b,color:#ffffff
    classDef admin fill:#232f3e,stroke:#ff9900,color:#ffffff
    classDef logic fill:#1a7f5a,stroke:#0d4f3b,color:#ffffff
    classDef model fill:#146eb4,stroke:#0d4f8b,color:#ffffff
    classDef data fill:#3b48cc,stroke:#232f3e,color:#ffffff
    class CF,Cognito edge
    class ChatUser,ChatUI chat
    class Admin,AdminUI admin
    class Router logic
    class Helpers,Tiers model
    class Policy,Audit data
```

**Key governance point:** the app sends only a *prompt* to the router. The router
reads the admin-set policy from DynamoDB and applies it — caller-supplied model or
budget parameters are ignored, so no one can bypass the policy.

> **Note:** The Workflow Lambda (P1) and its table remain deployed for reference, but the Workflow tab was removed from the dashboard UI to keep the demo focused on the router and cost comparison.

**Selectable model catalog** (any model can be assigned to any tier from the dashboard, prices per 1M tokens in/out):

| Model | Input | Output |
|-------|-------|--------|
| Nova Micro | $0.035 | $0.14 |
| Nova Lite | $0.06 | $0.24 |
| Nova Pro | $0.80 | $3.20 |
| Llama 4 Maverick | $0.24 | $0.97 |
| Llama 3.3 70B | $0.72 | $0.72 |
| Claude Haiku 4.5 | $1.00 | $5.00 |
| Mistral Pixtral Large | $2.00 | $6.00 |
| Claude Sonnet 4.6 | $3.00 | $15.00 |
| Claude Opus 4.8 | $5.00 | $25.00 |

### Request Flow

```mermaid
sequenceDiagram
    participant U as User (browser)
    participant D as Dashboard (CloudFront→ALB→Fargate)
    participant L as Router Lambda
    participant C as Classifier (Nova Micro)
    participant B as Tier model (via Strands)
    participant J as Judge (Nova Micro)
    participant DB as DynamoDB

    U->>D: Log in (Cognito) + submit prompt (HTTPS)
    D->>L: POST prompt only (SigV4 signed, IAM task role)
    L->>DB: Read active governance policy
    Note over L: Caller-supplied models/budget are ignored
    L->>C: Classify prompt difficulty
    C-->>L: EASY / MEDIUM / HARD -> starting tier

    loop until judge accepts, budget hit, or top tier reached
        L->>B: Generate answer at current tier
        B-->>L: Answer
        L->>J: Score answer vs prompt (0-1)
        J-->>L: Judge score
        alt score >= threshold
            Note over L: Accept - stop
        else score too low & budget remains
            Note over L: Escalate to next tier
        end
    end

    L->>DB: Log verdict, path, judge scores, cost
    L-->>D: Return answer + metadata

    D-->>U: Show response + metadata
```

**How it works (hybrid classify → answer → judge):**
1. **Classify** — a cheap model (Nova Micro) reads the prompt and predicts its difficulty (EASY / MEDIUM / HARD), picking the *starting* tier. Hard prompts skip straight to a capable model instead of wasting a cheap attempt first.
2. **Answer** — the chosen tier's model generates a response.
3. **Judge** — a separate, independent cheap model scores the answer's quality (0–1). This replaces the model grading itself, removing the conflict of interest.
4. If the judge score clears the acceptance threshold → accept. Otherwise → escalate to the next tier and repeat.
5. Circuit breaker halts escalation if the per-request budget cap is hit.
6. Every request is logged to DynamoDB with full cost/token metadata.

## Model Tiers

| Tier | Model | Cost (Input/Output per MTok) | Use Case |
|------|-------|------------------------------|----------|
| 1 | Amazon Nova Pro | $0.80 / $3.20 | Simple Q&A, extraction, classification |
| 2 | Claude Sonnet 4.6 | $3.00 / $15.00 | Summarization, analysis, code gen |
| 3 | Claude Opus 4.8 | $5.00 / $25.00 | Complex reasoning, mission-critical |

## Components

**Two Lambda functions + a hosted dashboard with two role-based experiences:**

- **Router Lambda (P0)** — Single-prompt intelligent routing. Enforces a central **governance policy** (models per tier, budget, quality threshold) that admins set; callers cannot override it.
- **Workflow Lambda (P1)** — Multi-step agentic workflows with per-workflow budget enforcement and halt-on-overrun (deployed, exercised via API — not surfaced in the dashboard UI).
- **Streamlit Dashboard** — one app, two experiences by Cognito role, on ECS Fargate behind CloudFront:
  - **Viewers → Chat:** a chatbot that routes each question through the governed router, showing which model answered and why. Plus the Naive-vs-Governed comparison.
  - **Admins → Management console:** set the org-wide model **Policy**, view **Metrics**, model **Savings**, and a **Test Bench** to inspect routing. What admins save here is the policy every chatbot request inherits.

## Prerequisites

- AWS CLI configured with credentials
- Node.js 18+ (for CDK)
- Docker running (CDK builds both the Lambda and dashboard container images)
- Bedrock model access enabled for Nova Pro, Claude Sonnet 4.6, and Claude Opus 4.8 in your target region
- (Optional) Python 3.10+ if you want to run the dashboard locally instead of using the hosted one

## Deploy to AWS (one command)

The easiest path is the deploy script — it checks prerequisites (Node, AWS CLI, Docker), verifies Bedrock model access in your region, bootstraps CDK if needed, and deploys the full stack:

```bash
./deploy.sh
```

Change the region any of these ways:

```bash
./deploy.sh --region us-east-1        # flag
AWS_REGION=us-east-1 ./deploy.sh      # env var
# or just run ./deploy.sh and type a region at the prompt
```

When it finishes it prints your live dashboard URL.

<details>
<summary>Manual steps (if you prefer)</summary>

`cdk deploy` provisions **everything** — the Lambdas, DynamoDB tables, the Fargate dashboard, the ALB, and the CloudFront distribution. Requires Docker running locally (CDK builds the Lambda and dashboard container images).

```bash
# 1. Install CDK dependencies
cd infra
npm install

# 2. Bootstrap CDK (first time in a new account/region)
npx cdk bootstrap

# 3. Deploy the full stack (region is picked up from your AWS CLI config)
npx cdk deploy
```
</details>

When it finishes, the `DashboardUrl` output is your live HTTPS dashboard — no local setup needed:

```
EscalationRouterStack.DashboardUrl = https://xxxxxxxxxx.cloudfront.net
```

Open that URL in a browser and you're done.

### Optional: run the dashboard locally instead

For development you can skip the hosted dashboard and run Streamlit on your laptop against the deployed Lambdas:

```bash
cd dashboard
pip install -r requirements.txt
export AWS_REGION="<your-region>"
export ROUTER_FUNCTION_URL="<RouterFunctionUrl from deploy output>"
export WORKFLOW_FUNCTION_URL="<WorkflowFunctionUrl from deploy output>"
streamlit run app.py   # http://localhost:8501
```

## Security Note

- **Dashboard login** — the dashboard is protected by Amazon Cognito. Everyone signs in (no open sign-up). Two roles: **admins** (management console) and **viewers** (chatbot). You create users in the Cognito console after deploy — no password is ever set on the command line.
- **Central governance policy** — the routing config (models per tier, budget, quality threshold) is stored server-side and set only by admins. The Router Lambda **ignores any model/budget parameters sent in a request**, so no caller — not even a compromised app — can bypass the admin's policy.
- **Lambda Function URLs** use AWS IAM authentication (SigV4 signed requests) — no public access
- **The hosted dashboard** runs on Fargate with an IAM task role — no credentials in the container; it's authorized only to invoke the two Lambdas, read the two DynamoDB tables, and authenticate users against Cognito (least privilege)
- **The ALB is not world-open** — its security group is locked to CloudFront's origin-facing managed prefix list, so only CloudFront can reach it
- **CloudFront** provides HTTPS via the default `*.cloudfront.net` certificate (no cert to manage)
- No hardcoded credentials, account IDs, or Lambda URLs anywhere in the code
- `.env` and `cdk.context.json` are gitignored — copy `.env.example` and fill in your own values

### Creating your first login (after deploy)

The Cognito user pool starts empty. Create your admin account in the console:

1. Open the Cognito console → user pool **`ai-governance-dashboard-users`** → **Users → Create user**
2. Don't send an invitation; set a username + password (8+ chars, upper/lower/digit); mark it permanent if offered
3. **Groups → `admins`** → add your user (or `viewers` for read-only)
4. Open the dashboard URL and sign in

The deploy script prints these steps with a direct console link at the end.

## Configuration

All tunable via Lambda environment variables (editable in the CDK stack or AWS Console):

| Variable | Default | Description |
|----------|---------|-------------|
| `CONFIDENCE_THRESHOLD` | `0.7` | Minimum judge score to accept an answer |
| `MAX_ESCALATION_TIER` | `3` | Highest tier allowed |
| `PER_REQUEST_BUDGET_CAP` | `1.00` | Max USD per request before circuit breaker |
| `HELPER_MODEL_ID` | `us.amazon.nova-micro-v1:0` | Cheap model used for the classify + judge steps |

## Project Structure

```
├── infra/                       # CDK infrastructure (TypeScript)
│   ├── bin/app.ts               # CDK app entry point
│   └── lib/                     # Stack definition (Lambdas + DynamoDB + Function URLs)
├── lambda/
│   ├── router/                  # P0: Model Escalation Router
│   │   ├── app.py               # Handler — classify, route, escalate, log
│   │   ├── classifier.py        # Prompt complexity classifier
│   │   ├── config.py            # Model tiers, thresholds, costs
│   │   └── requirements.txt
│   └── workflow/                # P1: Agentic Workflow with Cost Controls
│       ├── app.py               # Handler — multi-step workflow with budget controls
│       ├── config.py            # Shared model config
│       └── requirements.txt
├── dashboard/                   # Streamlit UI (role-based: Chat for viewers, management for admins)
│   ├── app.py                   # Auth gate + Chat / Comparison / Policy / Metrics / Savings / Test Bench
│   ├── .streamlit/config.toml   # Light theme
│   ├── Dockerfile               # Container for Fargate
│   └── requirements.txt
├── ENTERPRISE_USE_CASES.md      # Real-world scenarios and ROI framework
├── STATUS.md                    # Progress vs original spec
├── Token_cost_spec.md           # Full requirements spec
└── local_server.py              # Local Flask dev server (test without AWS)
```

## Cleanup

```bash
cd infra
npx cdk destroy
```

## Design Notes

### How Routing Decisions Are Made (hybrid: classify → answer → judge)

The router uses **two independent cheap-model checks** that bookend the expensive answer, so no model is ever grading its own work.

**1. Classify (before answering).** A cheap model (Nova Micro) reads the prompt and returns a difficulty label:

```
EASY   → start at Tier 1 (cheapest)
MEDIUM → start at Tier 2
HARD   → start at Tier 3 (skip the cheap models entirely)
```

This means a hard prompt goes straight to a capable model instead of wasting a cheap generation first — cheaper *and* faster on hard requests.

**2. Judge (after answering).** A separate, independent model scores the generated answer 0–1 on completeness, accuracy, and depth relative to what the prompt demanded. If the score clears the acceptance threshold, the answer is accepted; otherwise the router escalates and tries a stronger model.

**Why this beats self-assessment:**
- **No conflict of interest** — the judge did not write the answer, so it has no incentive to rate it highly (a model grading itself always sounds confident).
- **No wasted generations on hard prompts** — the classifier front-runs difficulty instead of always starting at Tier 1.
- **Two checks cover each other** — if the classifier under-shoots, the judge catches the weak answer and escalates; the classifier keeps the starting point sensible.

**Known limitations:**
- The judge is still an LLM — a cheap model can misjudge, especially subtle factual errors in expert domains. It reliably catches incompleteness, evasion, and obvious gaps.
- Predictive routing can *over*-shoot (classify an easy prompt as HARD and overpay); the classifier prompt biases toward starting cheap to mitigate this.
- Adds two small helper calls per request (~fractions of a cent with Nova Micro).

**Production upgrades (roadmap):**
- **Fine-tuned or ensemble judges** for higher-fidelity scoring
- **Token-level log probabilities** as an additional signal where the provider exposes them
- **Multi-sample consistency scoring** — run the prompt N times, low agreement = low confidence
- **Downstream signal loops** — user feedback (thumbs down, follow-ups) calibrates the judge

The **classify → answer → judge framework is the innovation**. Both signals are pluggable — the classifier and judge live in `classify_complexity()` and `judge_response()` in `lambda/router/app.py`, and the helper model is set via the `HELPER_MODEL_ID` env var.

### Why Strands Instead of Bedrock's Built-in Prompt Router

Amazon Bedrock has an "Intelligent Prompt Router" feature, but at time of writing it only supports two legacy Claude models. Strands Agents SDK:

- Supports every current Bedrock model (Nova, Claude 4.5+, etc.)
- Custom routing logic (our confidence-based escalation)
- Model-agnostic — trivial to add non-Bedrock providers later
- Production-proven at Amazon (used by Amazon Q Developer, AWS Glue)

### Why the Judge Acceptance Threshold Defaults to 0.7

The threshold is the minimum judge score required to accept an answer:
- **> 0.9** — very strict; escalates aggressively, favors quality over cost
- **~0.7** — balanced; accepts solid answers, escalates genuinely weak ones
- **< 0.5** — permissive; accepts shallow answers, favors cost over quality

Tunable per-request via the `confidence_threshold` parameter or the dashboard slider ("Judge acceptance threshold").

## What's Under the Hood

- **Strands Agents SDK** — Model-agnostic agent framework (Amazon-built, supports all Bedrock models)
- **Amazon Bedrock** — Foundation model access (Nova Pro, Claude family)
- **AWS Lambda** — Serverless compute for router and workflow endpoints
- **DynamoDB** — Audit log storage (PAY_PER_REQUEST — only charged when used)
- **CDK (TypeScript)** — Infrastructure as Code, deploys via CloudFormation
- **Streamlit** — Interactive dashboard
