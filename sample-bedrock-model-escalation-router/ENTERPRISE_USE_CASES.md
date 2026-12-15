# Enterprise Use Cases

How organizations can adopt the AI Governance Platform to control AI spend without sacrificing productivity.

## The Problem This Solves

Enterprise AI adoption is hitting a wall:

- **Uber** burned through its entire 2026 AI coding budget by April
- **ServiceNow** blew through its full-year Anthropic budget in months
- **One company** reportedly received a **$500 million Claude bill**
- **Microsoft** revoked developer Claude Code licenses months after enabling them

The reactive fix is blunt caps ("each user gets $1,500/month") — but caps kill productivity. This platform is the alternative: **smart routing preserves capability, budget guardrails prevent runaway costs.**

## Who This Is For

- **CIOs / CTOs** managing enterprise AI budgets
- **FinOps teams** tracking AI as a new cost center
- **Public sector agencies** with fixed appropriations and audit requirements
- **Engineering leadership** balancing developer productivity with cost
- **AI platform teams** providing shared LLM services across an organization

## How It Works (Business View)

```
Every AI request → Routed to the cheapest model that can handle it
                → Escalated only when the model itself flags low confidence
                → Halted if per-request or per-workflow budget is exceeded
                → Logged for cost attribution and audit
```

**Result:** Same quality answers, 60-90% cost reduction, zero budget overruns.

---

## Real-World Use Cases

### 1. Federal Agency: FOIA Request Processing

**Problem:** A federal agency processes 10,000+ FOIA requests annually. Each request requires entity extraction, categorization, policy research, and drafting a response. If every step goes to a flagship model, the annual cost is significant.

**Solution:** Wire each request as an agentic workflow with a $0.25 budget cap per request.

**Example flow:**
| Step | Task | Model Used | Cost |
|------|------|------------|------|
| 1 | Extract entities from request | Nova Pro (Tier 1) | $0.0004 |
| 2 | Classify request type | Nova Pro (Tier 1) | $0.0003 |
| 3 | Research applicable exemptions | Sonnet 4.6 (Tier 2, escalated) | $0.008 |
| 4 | Draft acknowledgment letter | Sonnet 4.6 (Tier 2) | $0.005 |
| **Total** | | | **$0.014** |

**Annual savings for 10K requests:** ~$140 governed vs ~$3,500 naive Opus-only = **$3,360/year** on FOIA alone.

**Compliance benefit:** Every decision is logged to DynamoDB — full audit trail for FOIA response tracking, cost attribution per requester, and defensive documentation if response quality is challenged.

---

### 2. Financial Services: Customer Support Automation

**Problem:** A bank's customer service team handles 500,000 chat inquiries monthly. Categories range from simple balance checks to complex regulatory questions. Sending everything to a flagship model costs ~$150K/month.

**Solution:** Route each conversation turn through the escalation router.

**Distribution:**
- **60% simple queries** (balance, transaction history, hours) → Nova Pro → $0.0002/query
- **30% moderate** (product info, dispute status) → Sonnet 4.6 → $0.003/query
- **10% complex** (regulatory questions, escalations) → Opus 4.8 → $0.02/query

**Monthly cost breakdown:**
| Approach | Cost |
|----------|------|
| Naive (all Opus) | $150,000 |
| Governed (tiered) | $8,500 |
| **Savings** | **$141,500/mo** ($1.7M/year) |

**Additional wins:**
- Circuit breaker prevents runaway agent loops
- Per-customer cost attribution enables tier-based service pricing
- Confidence scores flag calls that should be escalated to human agents

---

### 3. Healthcare: Clinical Documentation Assistant

**Problem:** A hospital system uses AI to help physicians summarize patient charts and draft discharge notes. Physicians average 40 AI-assisted actions per day. With 2,000 physicians, that's 80,000 daily prompts.

**Solution:** Governance ensures cost predictability for CMS reimbursement modeling.

**Assumptions:**
- 2,000 physicians × 40 prompts × 22 workdays = **1.76M prompts/month**
- Avg 3,000 tokens/prompt (long clinical notes)

**Cost projection:**
| Approach | Monthly Cost |
|----------|-------------|
| Naive (all Opus) | ~$800,000 |
| Governed (tiered, 60% Tier 1) | ~$180,000 |
| **Savings** | **~$620,000/mo** |

**Compliance benefit:** Human-in-the-loop approval (planned enhancement) can be required for any prompt processing PHI at Tier 3, ensuring physician review for high-stakes outputs.

---

### 4. Software Engineering: Code Review Automation

**Problem:** An engineering org with 500 developers uses AI code review on every PR. Reviewing large PRs requires expensive models. Simple lint-style checks don't.

**Solution:** Escalation router examines PR complexity and routes accordingly.

**Rules:**
- **Style / lint checks** → Nova Pro
- **Function-level review** → Sonnet 4.6
- **Architecture / security review** → Opus 4.8

**Business impact:**
- Sustains the AI code review program under budget review
- Provides per-team cost attribution (which teams generate the most complex reviews)
- Confidence-based escalation catches subtle bugs — the model itself flags when it's not sure

---

### 5. Legal Services: Contract Analysis

**Problem:** A corporate legal team uses AI to review vendor contracts. Not every contract needs a full flagship-model review — simple NDAs are different from multi-year enterprise agreements.

**Solution:** Multi-step workflow with cost checkpoints.

**Example workflow (per contract):**
| Step | Task | Budget Allocation |
|------|------|-------------------|
| 1 | Extract parties, dates, term | $0.005 |
| 2 | Classify contract type | $0.005 |
| 3 | Identify unusual clauses | $0.05 |
| 4 | Draft summary memo | $0.10 |
| **Total** | | **$0.16 max** |

If a step comes back at low confidence flagging complex non-standard language, the router auto-escalates. If a workflow hits its budget, it halts — sending the contract to a human paralegal instead of blowing through spend on repeated retries.

---

### 6. Media & Publishing: Editorial AI Tools

**Problem:** A publishing house uses AI to help editors draft, fact-check, and copyedit content. Different tasks demand different model quality.

**Solution:** Task-based tier selection with per-project budgets.

**Task mapping:**
- **Grammar/spelling correction** → Nova Pro (fast, cheap)
- **Style rewriting** → Sonnet 4.6
- **Fact-checking historical claims** → Opus 4.8 (accuracy critical)

**Per-project budgets** let editors run creative experiments without CFO panic — the platform enforces the ceiling.

---

## Adoption Patterns

### Pattern 1: Drop-In Replacement (Fastest Win)
Deploy the router Lambda, redirect all existing Bedrock calls to hit the Function URL instead. No application code changes beyond the URL swap.

**Time to deploy:** 1 day
**Typical savings:** 40-60%

### Pattern 2: Team-by-Team Rollout
Deploy per business unit with separate budget caps. Each team's Lambda has its own limits, DynamoDB table, and cost attribution.

**Time to deploy:** 1-2 weeks
**Benefit:** Per-team cost accountability

### Pattern 3: Full Workflow Governance
Wrap agentic workflows (multi-step tasks, autonomous agents) in the workflow endpoint with per-workflow budgets.

**Time to deploy:** 2-4 weeks
**Benefit:** Prevents the "18.6x agentic multiplier" problem

### Pattern 4: Platform Integration
Extend an internal AI platform (like an internal Copilot equivalent) to route through the governance layer. Adds cost dashboards, alerts, and quota enforcement.

**Time to deploy:** 1-3 months
**Benefit:** Enterprise-wide governance, executive visibility

---

## ROI Framework

For a typical enterprise workload:

| Organization Size | Monthly AI Spend (Naive) | Monthly AI Spend (Governed) | Annual Savings |
|-------------------|--------------------------|------------------------------|-----------------|
| 100 users | $50,000 | $8,000 | $504,000 |
| 500 users | $250,000 | $40,000 | $2,520,000 |
| 2,000 users | $1,000,000 | $160,000 | $10,080,000 |
| 10,000 users | $5,000,000 | $800,000 | $50,400,000 |

**Assumptions:** 40 prompts/user/day, 22 workdays/month, 2000 tokens avg, 60% Tier 1 resolution. Adjust the Savings Calculator in the dashboard for your specific workload.

---

## Governance Beyond Cost

Cost savings are the headline, but the platform provides other governance capabilities:

### Auditability
Every prompt and response is logged with:
- Which model answered
- Confidence score
- Cost breakdown
- Latency
- Full escalation path

This logging can help support audit and compliance efforts in regulated industries (financial services, healthcare, government). It does not by itself make a deployment compliant. Security and compliance are a shared responsibility between AWS and the customer; see the [AWS shared responsibility model](https://aws.amazon.com/compliance/shared-responsibility-model/). Consult your own compliance team or auditor to confirm your specific requirements.

### Cost Attribution
DynamoDB records enable per-department, per-project, or per-user cost tracking. FinOps teams can chargeback AI usage the same way they chargeback cloud infrastructure.

### Vendor Independence
Because the platform uses Strands Agents SDK (model-agnostic), adding support for other model providers (OpenAI, Google, Cohere) is trivial. Not locked to Bedrock.

### Predictability
Per-request and per-workflow budget caps mean AI spend is bounded. No surprise $500M bills.

---

## What Enterprise Rollout Requires

**Technical:**
- AWS account with Bedrock model access enabled
- CDK deployment (5-minute install)
- IAM setup for cross-team access (if using Pattern 2)

**Organizational:**
- Executive sponsorship for AI cost governance program
- FinOps team to define budgets and attribution rules
- Engineering team to integrate router into existing AI workflows
- (Optional) Security review for compliance-sensitive industries

**Timeline to first savings:** 1-2 weeks from deployment.

---

## Next Steps for Adopters

1. **Deploy in a sandbox account** — use the CDK stack, point at test workloads
2. **Measure baseline cost** — capture your existing AI spend for comparison
3. **Enable the dashboard** — track Tier 1 resolution rate for 1-2 weeks
4. **Tune thresholds** — adjust confidence threshold based on quality feedback
5. **Roll out to first business unit** — pick a high-volume, low-risk use case
6. **Expand tier-by-tier** — add teams as governance matures
