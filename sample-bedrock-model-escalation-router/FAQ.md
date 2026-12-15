# Frequently Asked Questions

## General

### What does this platform do?
It routes AI prompts to the cheapest model that can handle them, and escalates to more capable (more expensive) models only when the model itself reports low confidence. The result is 40–90% lower AI spend without sacrificing answer quality, plus hard budget guardrails and a full audit trail.

### Who is this for?
Any organization scaling AI adoption and worried about cost: CIOs/CTOs managing AI budgets, FinOps teams treating AI as a new cost center, and engineering leadership balancing developer productivity against spend. See [ENTERPRISE_USE_CASES.md](ENTERPRISE_USE_CASES.md) for concrete scenarios.

### Is it actually deployed, or just a demo?
Fully deployed in AWS. Two Lambda functions, two DynamoDB tables, and the dashboard on ECS Fargate behind CloudFront — all provisioned via CDK. The dashboard makes real calls to Amazon Bedrock and logs to a real database.

---

## How It Works

### How does the router decide which model to use?
The router uses a hybrid **classify → answer → judge** flow. First a cheap classifier model reads the prompt and predicts its difficulty (EASY/MEDIUM/HARD), picking the starting tier. The chosen model generates an answer. Then a separate, independent judge model scores that answer (0–1). If the score clears the threshold (default 0.7), it's accepted; otherwise the router escalates to the next tier. A budget cap halts escalation.

### How is answer quality judged? Can you trust a model to grade itself?
It doesn't grade itself — that's the point. A **separate, independent model** (the "judge") scores each answer, so there's no conflict of interest (a model grading its own work always sounds confident). The judge reads the prompt and the answer together and rates completeness, accuracy, and depth relative to what the prompt demanded. It's still an LLM, so it's a strong signal rather than ground truth — a cheap judge reliably catches incompleteness and evasion but can miss subtle expert-domain errors. Both the classifier and judge are pluggable (`classify_complexity` and `judge_response` in `lambda/router/app.py`); production upgrades include fine-tuned/ensemble judges and log-probability signals.

### Why classify the prompt up front instead of just starting at Tier 1?
So hard prompts don't waste a cheap generation before escalating. The classifier sends an obviously complex prompt straight to a capable model — cheaper and faster than generating a Tier 1 answer, judging it as weak, and only then escalating. If the classifier under-shoots, the judge still catches the weak answer and escalates; the two checks cover each other.

### What is the budget cap / circuit breaker?
A per-request spending limit. If escalating to the next tier would push the request over the cap, escalation stops and the best answer so far is returned. This prevents runaway costs — no single request can rack up an unbounded bill.

### Can I choose which models fill each tier?
Yes. The dashboard lets you assign any model from a 9-model catalog (Nova Micro/Lite/Pro, Claude Haiku 4.5, Llama 3.3/4, Mistral, Claude Sonnet 4.6, Claude Opus 4.8) to any tier, with live pricing shown in the dropdown.

### Why Strands instead of calling Bedrock directly?
Two reasons. First, it's model-agnostic — the same code works across Nova, Claude, Llama, and Mistral, and it handles each provider's parameter quirks automatically. Second, it future-proofs against vendor lock-in: if a better model ships tomorrow, you swap the model ID and the routing logic doesn't change. Bedrock's own Intelligent Prompt Router only supports a couple of legacy models, which is why we built custom routing on Strands.

---

## Cost

### Doesn't running Lambda, DynamoDB, and the rest cost more than just using the expensive model?
No. The routing compute is negligible — Lambda and DynamoDB add roughly a thousandth of a cent per request, versus token costs measured in whole cents. Even counting the wasted lower-tier calls when a prompt escalates, total cost still drops ~50%. The only case where the overhead doesn't pay off is very low volume — but low-volume organizations don't have a cost problem to begin with. This is built for organizations running millions of prompts.

### What kind of savings are realistic?
For a 500-user organization at typical usage, roughly $250K/month (all-flagship) drops to ~$40K/month with routing — about $2.5M/year. Real-world deployments report 40–60% cost reduction. Use the Savings Calculator in the dashboard to model your own workload.

### What if the cheaper model gives a worse answer and it isn't caught?
That's the quality-vs-cost tradeoff, and it's tunable via the confidence threshold. Higher threshold = more escalation = more quality bias. Lower = more cost bias. It's a dial the customer controls per their risk tolerance. For high-stakes domains you'd add human-in-the-loop review (scoped as a next step).

---

## Production & Scale

### How would you take this to production?
The backend is already production-shaped — serverless, IAM-authenticated, Infrastructure-as-Code. Hardening for enterprise adds four things: an API Gateway with real auth for multi-tenant access, CloudWatch alarms on spend thresholds, org- and team-level budget quotas for FinOps chargeback, and a CI/CD pipeline. All additive, not a rewrite. In production, apps call the Lambda API directly; the dashboard is one reference client.

### Does it scale?
The governance layer (the Lambdas) auto-scales to thousands of concurrent requests — that's the real product, callable by any client. The Streamlit dashboard is a reference UI, fine for internal/demo use; for a high-traffic customer-facing app you'd swap it for a React frontend hitting the same APIs. The real throughput ceiling is your Bedrock quota, not the infrastructure.

### Can it use models outside Bedrock, like OpenAI or Gemini?
Yes — that's the payoff of building on Strands. It's model-agnostic by design. Today it routes across everything available on Bedrock; adding an external provider is a configuration change, not an architecture change.

---

## Security & Deployment

### How is access secured?
Multiple layers. The **dashboard requires login** via Amazon Cognito — users authenticate with a username/password, and there's no open sign-up (admins create accounts). Lambda endpoints use AWS IAM authentication (SigV4-signed requests only, no public access). The dashboard container runs with a least-privilege IAM role that can only invoke those two Lambdas, read the two tables, and authenticate users against Cognito. The load balancer is locked to CloudFront's origin-facing prefix list so only CloudFront can reach it, and CloudFront provides HTTPS. No credentials are hardcoded anywhere, and the deploy never sets a password on the command line — you create your admin user directly in the Cognito console.

### Can different users have different access levels?
Yes — they're two different experiences, not just different permissions. **Viewers** land on a **chatbot**: they ask questions and get answers (with a small line showing which model answered and why), plus the cost comparison. They have no governance controls. **Admins** land on a **management console**: set the org-wide model policy, view metrics, model savings, and a test bench. This separates the people who *use* AI (viewers/chat) from the people who *govern* it (admins). A user's group is set in the Cognito console; the app routes them to the right experience on login.

### How does an application (not a person) use the governance system?
Two distinct surfaces. **People** use the Cognito-protected dashboard to configure, demo, and monitor. **Applications** bypass the dashboard entirely and call the **Router Lambda's Function URL directly** — a signed HTTPS POST with the prompt and any tier/budget parameters, getting back the routed answer plus full cost metadata. The dashboard is an admin/observability layer; the Lambda API is the actual governing engine that an app integrates against. See PRODUCTION.md for the integration pattern.

### How hard is it for someone else to deploy?
One command. `./deploy.sh` checks prerequisites, verifies your Bedrock model access, bootstraps CDK, deploys the full stack, and prints your live URL. Clone the repo and you're running in your own AWS account in about ten minutes. See the [README](README.md) for details.

### What regions does it work in?
Any region where the required Bedrock models are available. The deploy script lets you choose the region (`--region` flag, `AWS_REGION` env var, or interactive prompt) and verifies model access before deploying. `us-east-1` and `us-west-2` have the widest model availability. Note: the model IDs use `us.*` inference profiles; EU/APAC regions may need `eu.*`/`apac.*` prefixes.

---

## Roadmap

### What would you build with more time?
Three things: human-in-the-loop approval gates for high-cost actions, a higher-fidelity judge (fine-tuned or ensemble scoring), and CloudWatch-based real-time spend alerting. None change the core — they deepen it.
