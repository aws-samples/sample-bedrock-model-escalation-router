# Path to Production

This document explains how to take the AI Governance Platform from its current
(fully-deployed, demo-ready) state to a hardened production deployment, and gives
an honest AWS Well-Architected assessment of where it stands today.

> **Honest framing:** The solution is built on Well-Architected *principles* and is
> production-*shaped* — serverless, IAM-secured, Infrastructure-as-Code, cost-optimized
> by design. It does not yet *fully meet* the framework; the gaps are a standard
> hardening layer that is **additive, not a re-architecture.**

---

## Two ways to use the system: Admin dashboard vs. Application integration

This is the most important thing to understand about deploying the platform. There
are **two separate surfaces**, for two different audiences.

### 1. The Admin Dashboard (for people)

The Streamlit dashboard is the **governance and observability layer** — used by the
people who run the AI program, not by end-user traffic.

- **Who:** platform admins, FinOps, program managers
- **Auth:** Amazon Cognito login (admins vs viewers — see below)
- **What they do:** configure tiers and models, set budgets and thresholds, run the
  cost comparison, watch live metrics, demo the system
- **It is not in the request path** of a production application — it's a control panel

**Role separation (Cognito groups):**

| Group | Sees | Can do |
|-------|------|--------|
| `admins` | All tabs — Comparison, Router, Savings, Metrics | Configure routing, pick models per tier, set budgets/thresholds, view everything |
| `viewers` | Comparison + Metrics only | Observe cost/behavior read-only; cannot change routing |

This lets you give leadership and finance **read-only visibility** without handing
them the controls that change how prompts are routed.

### 2. The Router API (for applications)

Your actual application — a chatbot, an internal tool, a document pipeline — does
**not** go through the dashboard. It calls the **Router Lambda's Function URL
directly**:

```
POST https://<router-function-url>/
Authorization: <SigV4-signed with the caller's IAM credentials>
Content-Type: application/json

{
  "prompt": "Summarize this contract...",
  "confidence_threshold": 0.7,        // optional
  "max_tier": 3,                      // optional
  "budget_cap": 1.00,                 // optional
  "tier_models": {                    // optional — override models per tier
    "1": "us.amazon.nova-pro-v1:0",
    "2": "us.anthropic.claude-sonnet-4-6",
    "3": "us.anthropic.claude-opus-4-8"
  }
}
```

Response:

```json
{
  "response": "…the routed answer…",
  "final_model": "Nova Pro",
  "final_tier": 1,
  "escalation_path": ["Nova Pro"],
  "classification": { "category": "easy", "starting_tier": 1 },
  "confidence_scores": [0.98],
  "tokens_used": { "input": 154, "output": 19, "total": 173 },
  "total_cost_estimate": 0.0008,
  "latency_seconds": 0.8
}
```

So the mental model is:

```
   People ─────────▶ Cognito-protected Dashboard  ─┐
                     (configure, observe, demo)     │  both read/write the same
                                                     ├─ Lambdas + DynamoDB
   Your App ────────▶ Router Lambda Function URL  ──┘
                     (SigV4-signed, in the request path)
```

The dashboard governs and observes; the Lambda API is the engine your app integrates
against. Everything the app does is logged to DynamoDB, so the dashboard's metrics
reflect real application traffic.

---

## Path to production — what to add

The backend is already serverless, IAM-authenticated, and Infrastructure-as-Code.
Hardening for a real enterprise deployment means adding the following. None require
re-architecting the core.

### Operational Excellence
- [ ] **CI/CD pipeline** — deploy via CodePipeline/GitHub Actions/GitLab CI instead of a manual `cdk deploy`; run tests and require approval before prod
- [ ] **CloudWatch dashboards** — surface Tier-1 resolution rate, cost/request, escalation rate, latency as live operational metrics
- [ ] **CloudWatch alarms** — alert on spend thresholds, error rates, DLQ depth
- [ ] **Runbooks** — documented response for common failures (Bedrock throttling, model access revoked)

### Security
- [ ] **WAF on CloudFront** — rate limiting, IP allow/deny, common-exploit rules
- [ ] **Secrets Manager** — move any future secrets out of env vars
- [ ] **Cognito hardening** — MFA, stronger password policy, advanced security features (compromised-credential detection)
- [ ] **VPC isolation** for the Lambdas if the workload requires network segmentation
- [ ] **Audit-log retention & encryption** — explicit KMS keys and lifecycle policies on the DynamoDB audit trail
- [ ] **API auth for applications** — the Router URL uses IAM (SigV4) today; for external callers, front it with API Gateway + API keys / Cognito authorizer / usage plans

### Reliability
- [ ] **Dead Letter Queues** on both Lambdas for failed invocations
- [ ] **Retry with backoff** on Bedrock throttling (429s)
- [ ] **Fargate `desiredCount` ≥ 2** and multi-AZ for the dashboard (currently a single task)
- [ ] **Multi-region** failover if the workload is business-critical
- [ ] **Provisioned concurrency** on the Router Lambda to eliminate cold-start latency

### Performance Efficiency
- [ ] **Prompt caching** — cache responses for repeated/identical prompts (Bedrock prompt caching or an app-layer cache) for large additional savings
- [ ] **Tune the helper calls** — the classify + judge steps add ~1–2s; batch or parallelize where possible
- [ ] **Right-size Fargate** based on real dashboard traffic

### Cost Optimization
- [ ] **Drop the always-on dashboard infra in pure-API deployments** — if you only need the governing API, you don't need Fargate/ALB/NAT (~$70/mo); apps call the Lambda directly and cost becomes pure pay-per-use
- [ ] **Per-team/per-project budget quotas** stored in DynamoDB for FinOps chargeback
- [ ] **Savings Plans / committed use** only relevant at very high sustained volume
- [ ] **Dynamic model pricing via the AWS Price List API** — today per-token prices are a maintained config (a `MODEL_CATALOG` table used for cost calculation and dashboard labels), which is accurate but goes stale if AWS changes rates. In production, fetch on-demand Bedrock pricing from the AWS Price List API (`pricing:GetProducts`, callable in us-east-1 / ap-south-1) and cache it, so prices never drift. Note the parsing is non-trivial: Price List SKUs must be matched to the right model, region, and input-vs-output usage type, and the Price List model IDs don't map 1:1 to the inference-profile IDs used at runtime — so a mapping + caching layer is required. The routing logic is unaffected; it's purely where the numbers come from.

### Cost governance depth (the product's own domain)
- [ ] **Human-in-the-loop approval gates** for high-cost actions (scoped, not yet built)
- [ ] **Org- and team-level budgets** with monthly quota tracking and hard cutoffs
- [ ] **Higher-fidelity judge** — fine-tuned or ensemble scoring model in place of the cheap single judge

---

## AWS Well-Architected assessment (honest)

| Pillar | Status | Strengths today | Key gaps for production |
|--------|--------|-----------------|-------------------------|
| **Operational Excellence** | Partial | IaC (CDK), one-command deploy, CloudWatch logs, DynamoDB audit trail | No CI/CD, no dashboards/alarms, no runbooks |
| **Security** | Strong | Cognito dashboard login w/ role groups, IAM auth on Lambdas, least-privilege task role, ALB locked to CloudFront, HTTPS, no hardcoded secrets | WAF, MFA, Secrets Manager, VPC isolation, API Gateway for external callers |
| **Reliability** | Partial | Serverless auto-scaling, multi-AZ ALB/CloudFront, managed Bedrock | DLQs, Bedrock retry/backoff, ≥2 Fargate tasks, multi-region |
| **Performance Efficiency** | Strong | Right-sizing models to tasks *is* the product; serverless scales to demand; classifier avoids wasted generations | Prompt caching, provisioned concurrency, helper-call latency tuning |
| **Cost Optimization** | Strong | The entire solution is a cost-optimization tool; pay-per-use; cheapest-first routing; budget circuit breaker; full cost attribution | Per-team budget quotas; drop dashboard infra in API-only mode |
| **Sustainability** | Partial | Serverless scales to zero; routing to smaller models = less compute/energy per request | Always-on NAT/ALB/Fargate consume resources at idle |

**One-paragraph summary for reviewers:**

> The platform is built on Well-Architected principles — IAM least-privilege,
> Infrastructure-as-Code, serverless auto-scaling, Cognito-based access control, and
> cost-optimization as the core design goal. The Security, Performance, and Cost
> pillars are strong; Operational Excellence, Reliability, and Sustainability are
> partially addressed. Reaching full production maturity is a standard hardening
> layer — CI/CD, CloudWatch alarms/dashboards, WAF + MFA, DLQs and multi-AZ/region
> reliability, and per-team budget governance — none of which require changing the
> core architecture.

---

## Deployment recap

- **Full stack (dashboard + API):** `./deploy.sh` — provisions Lambdas, DynamoDB,
  Cognito, Fargate/ALB/CloudFront. Create your admin user in the Cognito console (see README).
- **API-only (production apps):** deploy the same stack and simply don't use the
  dashboard — point your application at the Router Function URL. Or strip the
  dashboard constructs from the CDK stack to drop the ~$70/mo always-on infra.

---

## Scaling to a large-scale solution

The current deployment is single-account, single-tenant. This section lays out the
architectural paths to take it to enterprise scale and, ultimately, to a packaged
AWS solution others can deploy. These are presented as **options with tradeoffs** —
not a single prescribed path — because the right choice depends on the target
customer's account structure, isolation requirements, and scale.

### The scaling dimensions

Four independent axes to scale along. A given deployment picks a point on each:

| Dimension | Small (today) | Large-scale options |
|-----------|---------------|---------------------|
| **Tenancy** | One org, one policy | Many orgs/teams, per-tenant policy & attribution |
| **Accounts** | One AWS account | Hub-and-spoke, or per-account with central rollup |
| **Traffic** | Dashboard + occasional API | High-throughput API in the request path of production apps |
| **Distribution** | You deploy it | Others deploy it (reference architecture / Marketplace) |

### 1. Multi-tenancy (many orgs/teams, one deployment)

The natural first step. One deployment serves multiple business units, each with its
own policy and cost attribution.

- **Identity:** add an `org` / `team` attribute to Cognito users (custom attribute or
  group). Pass it through on every request.
- **Per-tenant policy:** change the policy table key from a single `active` record to
  `policy_id = <org>` — each org gets its own models/budget/threshold. The router
  loads the caller's org policy instead of one global policy.
- **Attribution:** log `org` on every request → the metrics/cost dashboard breaks down
  by org, enabling FinOps chargeback ("marketing spent $X, engineering $Y").
- **Isolation:** DynamoDB partitions naturally by tenant key; no new infrastructure.

**Tradeoff:** all tenants share one account's Bedrock quota and blast radius. Fine for
teams within one company; not sufficient for isolating untrusted third parties.

### 2. Multi-account patterns

For enterprises with strict account boundaries (the AWS-recommended posture), there
are two established patterns:

**a) Hub-and-spoke (centralized governance)**
- A central "governance account" hosts the Router Lambda + policy + audit store.
- Spoke accounts (per business unit) call the router **cross-account** via assumed IAM
  roles or a shared API Gateway with a resource policy.
- **Pro:** one place to set policy, one audit trail, centralized Bedrock cost.
- **Pro:** consistent governance across the whole org — no BU can opt out.
- **Con:** the central account is a shared dependency and a potential bottleneck; needs
  HA (multi-AZ, provisioned concurrency) and careful cross-account IAM.

**b) Distributed with central rollup (per-account autonomy)**
- Each account/OU deploys its own copy of the stack (via the CDK app or a Service
  Catalog product — see below).
- Each writes audit/metrics to its own store, then exports to a **central data lake**
  (S3 + Glue + Athena, visualized in QuickSight) in a logging account.
- **Pro:** full account isolation and per-BU autonomy; blast radius contained.
- **Pro:** scales to any number of accounts under AWS Organizations.
- **Con:** policy is per-account (no single global lever) unless layered with an
  org-wide config distribution mechanism (e.g. SSM Parameter Store shared via RAM, or
  a config-sync pipeline).

**Rule of thumb:** hub-and-spoke when the customer wants *one throat to choke* on AI
governance; distributed-with-rollup when account isolation or BU autonomy dominates.

### 3. High-throughput / production request path

Today the dashboard is the main client and the Router URL uses IAM auth. For apps
putting the router in their live request path at scale:

- **Front the router with API Gateway** — API keys / usage plans per consumer, request
  throttling, WAF, and revocable credentials (better than raw IAM for many callers).
- **Provisioned concurrency** on the Router Lambda to eliminate cold starts.
- **Response caching** — cache identical prompts (app-layer or Bedrock prompt caching)
  for large additional savings on repetitive traffic.
- **Async / batch mode** — for non-interactive workloads (nightly document processing),
  add an SQS-fed batch path using the Bedrock Batch API (50% cheaper) rather than the
  synchronous router.
- **Bedrock quota management** — at very high volume, request quota increases and
  spread across regions; the router's model-agnostic design makes multi-region routing
  a config change.

### 4. Packaging it as an AWS solution (the productization goal)

To turn this into something others deploy with minimal effort — an AWS "solution":

- **AWS Solutions Library / reference architecture:** publish the CDK app + a landing
  page + architecture diagram + one-click deploy. The `deploy.sh` and CDK stack are
  already 90% of this.
- **CloudFormation one-click / `cdk deploy` template:** a single template (or a
  generated CloudFormation from `cdk synth`) with parameters for region, model tiers,
  and budgets — deployable from the console "Launch Stack" button.
- **AWS Service Catalog product:** package the stack as a Service Catalog product so a
  central cloud team can let business units self-serve deployments with guardrails
  pre-baked (this is the enterprise-internal distribution path).
- **AWS Marketplace (SaaS or AMI/container):** for external distribution, either a
  deployable product or a SaaS offering with metered billing. Requires a billing
  integration and a hardened multi-tenant control plane (Section 1).
- **Landing Zone / Control Tower integration:** for the distributed multi-account model,
  ship it as a Customization for Control Tower (CfCT) so it auto-deploys into new
  accounts as an OU baseline — governance is present the moment an account is created.

**What productization requires beyond the current code:**
1. Multi-tenancy (Section 1) — a productized solution almost always needs tenant isolation
2. Parameterized deployment — expose region/models/budgets as stack parameters, not hardcoded defaults
3. The hardening layer from "Path to production" above (CI/CD, alarms, WAF, DLQs)
4. Metered usage + billing if sold as SaaS
5. Documentation, a reference architecture diagram, and a support/update model

### Recommended sequence

If pursuing the productized-solution goal, a sane order:

1. **Multi-tenancy** (per-org policy + attribution) — unlocks everything else
2. **Parameterize the CDK** for clean per-customer deploys
3. **API Gateway + usage plans** for the production request path
4. **Package as a CloudFormation one-click / Service Catalog product**
5. **Central rollup (data lake)** for multi-account visibility
6. **Marketplace / Solutions Library listing** once the above is hardened

None of these change the core routing engine — the classify → answer → judge Lambda
stays the same. Scaling is about **tenancy, distribution, and packaging around it**,
not rebuilding it.
