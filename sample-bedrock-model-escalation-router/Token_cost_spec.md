# AI Governance Platform — Specification


## Problem Statement

### The Token Crisis Has Arrived

Public sector organizations scaling generative AI are hitting an inflection point: **the token bill has come due**. What began as enthusiastic AI adoption — "use the best models, move fast, costs be damned" — has become an existential budget crisis.

> *"In April and May, I started hearing from companies: 'Oh my god, we are 3x over our entire 2026 token budget and it's only April.' We started hearing existential crises, and the whole conversation shifted from tokenmaxxing and 'go fast' to 'we need guardrails, how do we control this?'"*
> — J.R. Storment, Executive Director, FinOps Foundation ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

The scale of the problem is staggering:
- **Uber** exhausted its entire 2026 AI coding budget by April — just four months into the year
- **ServiceNow** blew through its full-year Anthropic budget in the first few months of 2026
- **One company** reportedly received a **$500 million Claude bill** after forgetting to set usage limits
- **Microsoft** revoked its developers' Claude Code licenses months after enabling them

> *"It's like the crack-cocaine epidemic. They let you try it to get you hooked on it, and now you're kind of beholden to it."*
> — Chris Reed, Senior Director of IT Finance, Priceline ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

### The Conversation Has Shifted

Enterprise AI buyers are no longer asking "Is it good enough?" — they're asking "Can we afford it?"

> *"Six months ago, I would have a conversation with a customer and it would be all about 'What can it do? Is it good enough?' Our conversations are never about that now. Now the conversations are about, 'hey, we're spending so much. What visibility do you have? What auditability do you have? What token controls do you have? What is the efficiency of your models?'"*
> — Alexander Embiricos, Head of Enterprise, OpenAI ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

### Federal Agencies Face Compounding Challenges

Federal agencies are scaling generative AI rapidly across mission-critical workloads: **code generation, casework, FOIA processing, document review, inspections, audits, policy analysis, and acquisition support**. Many agencies now operate multiple LLM platforms simultaneously — Anthropic Claude, Google Gemini, and OpenAI ChatGPT — often within the same organization.

> *"After listening to Sri Mantha, Acting CIO of FDA, speak about token efficiency at the AFCEA event on Tuesday, May 26, it made me think of various token efficiency practices."*
> — Sam Rossoshek, CEO, DAS Federal ([OrangeSlices, May 2026](https://orangeslices.ai/maximizing-llm-token-and-cost-efficiency-for-federal-ai-platforms/))

The bottleneck has shifted from **access to efficiency**: how much useful output an agency gets from each token its LLM platform consumes.

### Three Compounding Cost Risks at Scale

Public sector organizations adopting generative AI face three interconnected cost risks:

| Risk | Impact | Evidence |
|------|--------|----------|
| **1. Uncontrolled token spend** | Budget exhaustion in months, not years | Uber burned 2026 budget by April; per-engineer costs range $150-$2,000/month |
| **2. Agentic AI multiplier** | Autonomous agents multiply consumption exponentially | Per-developer consumption rose 18.6x in nine months (Jellyfish) |
| **3. ROI uncertainty** | Productivity gains don't justify cost increases | Heavy AI users are 2x productive but spend 10x tokens (Faros AI) |

### The Visibility Gap

Organizations lack the tools to understand where their money is going:

> *"I started my career in telecom expense management, and I'm seeing all the same parallels, from telecom to cloud to AI. Anytime you introduce something new, it's ripe for billing errors and audit and optimization opportunities."*
> — Chris Reed, Senior Director of IT Finance, Priceline ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

> *"Tracking cloud costs is a hundreds-of-millions-of-rows-a-month data problem. Tracking token costs is a trillions-of-rows-a-month data problem."*
> — J.R. Storment, Executive Director, FinOps Foundation ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

### The Core Problem

**No unified framework exists** to enforce:
- Cost-tiered model routing (right-size models to tasks)
- Budget controls and spending guardrails
- Agentic workflow cost governance
- Visibility into cost-per-outcome metrics

This exposes public sector organizations to **budget overruns and inability to demonstrate ROI** — threatening the sustainability of AI programs at the exact moment they're becoming mission-critical.

---

## Solution Overview

An **Intelligent Model Router** with two core components:

### Component 1: Model Escalation Router

**What it does:** Routes prompts to cost-efficient models first; escalates to more capable (expensive) models only when output quality is insufficient.

> *"Right-size the model — Route classification, extraction, and OCR-postprocessing to lighter models; reserve the flagship tier for synthesis tasks that require citations and reasoning."*
> — Lever #7, DAS Federal Token Efficiency Framework ([OrangeSlices, May 2026](https://orangeslices.ai/maximizing-llm-token-and-cost-efficiency-for-federal-ai-platforms/))

**Functional Requirements:**

| ID | Requirement |
|----|-------------|
| MER-1 | System SHALL classify incoming prompts by complexity (simple Q&A, summarization, reasoning, code generation) |
| MER-2 | System SHALL route prompts to Tier 1 models (low-cost: Nova Pro, Haiku) by default |
| MER-3 | System SHALL evaluate response quality using automated confidence scoring |
| MER-4 | System SHALL escalate to Tier 2 (Sonnet) if confidence score < configurable threshold |
| MER-5 | System SHALL escalate to Tier 3 (Opus) only if Tier 2 also fails confidence check |
| MER-6 | System SHALL enforce per-request budget caps and stop escalation if exceeded (circuit breaker) |
| MER-7 | System SHALL support user-initiated escalation override with mandatory logging |
| MER-8 | System SHALL record: model tier used, confidence score, escalation path, tokens consumed, cost estimate |

**Model Tiers:**

| Tier | Models | Use Cases | Relative Cost |
|------|--------|-----------|---------------|
| Tier 1 | Nova Pro, Claude Haiku | Simple Q&A, extraction, classification | $ (lowest) |
| Tier 2 | Claude Sonnet | Summarization, analysis, standard code generation | $$ |
| Tier 3 | Claude Opus | Complex reasoning, synthesis with citations, mission-critical tasks | $$$ (highest) |

**Configurable Parameters:**
- Confidence threshold (default: 0.7)
- Per-request budget cap (USD)
- Max escalation tier per user role
- Prompt classification rules

---

### Component 2: Agentic Cost Controls

**What it does:** Governs multi-step AI agent workflows with cost-aware checkpoints that prevent runaway token consumption — directly addressing the 18.6x consumption multiplier from agentic AI.

> *"Per-developer consumption rising about 18.6x in nine months... expenditure on AI is exploding in large part due to agentic features."*
> — Nicholas Arcolano, Head of Research, Jellyfish ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

**Functional Requirements:**

| ID | Requirement |
|----|-------------|
| ACC-1 | System SHALL enforce per-workflow token budgets |
| ACC-2 | System SHALL apply cost checkpoints between workflow steps |
| ACC-3 | System SHALL halt workflow if cumulative cost exceeds budget threshold |
| ACC-4 | System SHALL support human-in-the-loop approval gates for high-cost actions |
| ACC-5 | System SHALL maintain complete audit trail of workflow costs (tokens, model tier, USD estimate per step) |
| ACC-6 | System SHALL apply model tier routing (Component 1) to each step within the workflow |

**Example Workflow with Cost Controls:**
1. User submits FOIA request analysis task (budget: $0.50)
2. Agent extracts entities from request (Tier 1 model) — Cost: $0.002
3. **Cost checkpoint**: Cumulative $0.002 < $0.50 budget ✓
4. Agent analyzes extracted entities (Tier 1 model, escalates to Tier 2) — Cost: $0.015
5. **Cost checkpoint**: Cumulative $0.017 < $0.50 budget ✓
6. Agent drafts response (Tier 2 model) — Cost: $0.08
7. **Cost checkpoint**: Cumulative $0.097 < $0.50 budget ✓
8. Agent finalizes and logs complete interaction with cost breakdown

**Configurable Parameters:**
- Per-workflow budget cap (USD)
- Per-step budget cap (USD)
- Cost checkpoint frequency (every step, every N steps)
- Human approval threshold (trigger review above X cost)

---

## Success Criteria

| Metric | Target | Measurement |
|--------|--------|-------------|
| **Cost reduction** | ≥60% of prompts resolved at Tier 1 without escalation | Escalation rate dashboard |
| **Budget compliance** | 100% of workflows complete within budget (zero overruns) | Workflow cost logs |
| **Latency** | Tier 1: < 2s; Escalated: < 8s end-to-end | Response time metrics |
| **Visibility** | Real-time cost-per-user, cost-per-workflow dashboards | Dashboard availability |
| **Auditability** | Full cost audit trail queryable in < 1 minute | Audit query latency |

---

## ROI Framework

### Quantified Cost Reduction Targets

Based on industry benchmarks and proven implementations:

> *"These have a projected 40-60% token cost reduction when generic and vendor-specific features are combined and have yielded at least 25-35% cost reduction results internally."*
> — Sam Rossoshek, CEO, DAS Federal ([OrangeSlices, May 2026](https://orangeslices.ai/maximizing-llm-token-and-cost-efficiency-for-federal-ai-platforms/))

| Optimization Lever | Expected Savings | Source |
|--------------------|------------------|--------|
| Model tier routing (Haiku/Nova → Sonnet → Opus) | 30-50% | Tier pricing differentials |
| Prompt caching (stable system prompts) | Up to 90% on cached input | Anthropic: $0.30 vs $3.00/MTok |
| Batch API for async workloads | 50% flat discount | All major providers |
| Reasoning effort controls | 15-25% on routine tasks | Low vs high effort parameter |
| Context management (reset, summarize) | 20-40% | DAS Federal internal results |
| **Combined operational + vendor features** | **40-60%** | OrangeSlices benchmark |

### The Productivity Paradox

Cost savings must be weighed against productivity reality:

> *"Heavy AI users are about twice as productive as those who used AI less, but they spent 10x the number of tokens to get there."*
> — Nicholas Arcolano, Head of Research, Jellyfish ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

> *"Whether extreme spend pays off comes down to the ultimate business value of shipped code (e.g., revenue), which most companies still can't measure."*
> — Nicholas Arcolano, Jellyfish ([TechCrunch, June 2026](https://techcrunch.com/2026/06/05/the-token-bill-comes-due-inside-the-industry-scramble-to-manage-ais-runaway-costs/))

**This platform addresses the paradox by:**
- Routing 60%+ of routine tasks to Tier 1 models without sacrificing quality
- Reserving expensive models for tasks that genuinely require synthesis and reasoning
- Providing visibility into cost-per-outcome, not just cost-per-token

### ROI Calculation Model

For a federal agency with 500 AI-enabled users:

| Metric | Before Platform | After Platform | Savings |
|--------|-----------------|----------------|---------|
| Average monthly spend | $500,000 | $200,000-$300,000 | $200,000-$300,000/month |
| Budget exhaustion timeline | 4 months | 12+ months | Sustainable program |
| Tier 1 resolution rate | ~20% (users default to best models) | ≥60% | 3x improvement |
| Workflow budget overruns | Untracked/frequent | 0% | Budget compliance |
| Audit query time | Hours-to-days | < 1 minute | Operational efficiency |

### The Alternative: Reactive Caps

Without a governance platform, organizations resort to blunt instruments:

> *"Uber is now capping each employee at $1,500 per tool per month in token spend."*
> — Forbes, June 2026

Caps address cost but kill productivity. **This platform enables intelligent cost control without sacrificing capability.**

### Business Value Beyond Cost

| Value Driver | Impact |
|--------------|--------|
| **Sustainability** | AI programs survive budget reviews and become institutional capabilities |
| **Predictability** | Per-workflow budgets prevent surprise overruns |
| **Visibility** | Cost-per-user, cost-per-project, cost-per-outcome dashboards |
| **Control** | Configurable thresholds, not vendor black-box routing |
| **Accountability** | Full audit trail for financial reporting |

---



## Design Guidance

This section provides technology direction and implementation pointers for the design document.

### Technology Stack

| Layer | Recommended Technology | Rationale |
|-------|------------------------|-----------|
| **Agent Framework** | [Strands Agents SDK](https://strandsagents.com/) | Model-agnostic; supports multi-model routing; production-ready (used by Amazon Q Developer, AWS Glue); Graphs primitive ideal for escalation workflow |
| **LLM Provider** | Amazon Bedrock | FedRAMP authorized; supports Nova, Claude Haiku/Sonnet/Opus; native guardrails integration |
| **Orchestration** | Strands Graphs | Deterministic workflow control with conditional routing — perfect for confidence-based escalation |
| **Guardrails** | Amazon Bedrock Guardrails | Native denied-topic policies; content filters; integrates with Strands |
| **Infrastructure** | AWS Lambda, DynamoDB, S3, CloudWatch | Serverless; scales to zero; federal compliance ready |

### Why Strands (Not Bedrock Intelligent Prompt Router)

Bedrock's Intelligent Prompt Router currently supports only two legacy models. Strands provides:
- Support for all Bedrock models (Nova, Claude family, etc.)
- Custom routing logic with confidence-based escalation
- Graphs primitive for deterministic multi-step workflows
- Model-agnostic design (can add non-Bedrock models if needed)
- Production-proven at Amazon scale

### Implementation Priority

For hackathon timeline, implement in this order:

| Priority | Component | Scope | Rationale |
|----------|-----------|-------|-----------|
| **P0 (MVP)** | Model Escalation Router | MER-1 through MER-8 | Core value proposition; demonstrates cost savings |
| **P1** | Agentic Cost Controls | ACC-1, ACC-3, ACC-5 | Addresses 18.6x agentic multiplier; extends P0 routing |

### Key Design Decisions to Make

| Decision | Options | Considerations |
|----------|---------|----------------|
| **Confidence scoring** | LLM self-assessment, output length heuristics, classifier model | LLM self-assessment is simplest; add "confidence: high/medium/low" to system prompt |
| **Prompt classification** | Rule-based (keywords), classifier model, LLM-based | Start with rule-based for MVP; can enhance later |
| **Configuration storage** | DynamoDB, Parameter Store, S3 | DynamoDB for queryable config (budgets, thresholds) |
| **Cost tracking** | Real-time calculation, batch aggregation | Real-time for budget enforcement; batch for dashboards |
| **Audit log format** | JSON lines in S3, CloudWatch Logs, OpenSearch | S3 + Athena for cost-effective queryable logs |




### Demo Scenario

For hackathon demo, implement this end-to-end flow:

**Scenario 1: Single Request with Escalation**
1. **Input**: User submits prompt "Summarize this policy document: [text]"
2. **Classification**: System identifies as "summarization" task
3. **Tier 1**: Routes to Nova Pro; generates summary
4. **Confidence check**: Model self-reports confidence 0.65 (below threshold)
5. **Escalation**: Routes to Sonnet; generates improved summary
6. **Confidence check**: Model self-reports confidence 0.85 (above threshold)
7. **Output**: Returns response with metadata:
   - Model used: Sonnet
   - Tier: 2
   - Escalation path: [Nova Pro → Sonnet]
   - Tokens: {input: 500, output: 200}
   - Cost estimate: $0.003
8. **Dashboard**: Shows this request in real-time metrics

**Scenario 2: Multi-Step Workflow with Budget Controls (P1)**
1. **Input**: User submits "Analyze this FOIA request and draft a response" (budget: $0.25)
2. **Step 1**: Extract entities (Tier 1) — Cost: $0.002 — Cumulative: $0.002 ✓
3. **Step 2**: Classify request type (Tier 1) — Cost: $0.001 — Cumulative: $0.003 ✓
4. **Step 3**: Research relevant policies (Tier 2, after escalation) — Cost: $0.05 — Cumulative: $0.053 ✓
5. **Step 4**: Draft response (Tier 2) — Cost: $0.08 — Cumulative: $0.133 ✓
6. **Output**: Complete response with cost breakdown per step
7. **Dashboard**: Shows workflow cost trajectory vs. budget

---

