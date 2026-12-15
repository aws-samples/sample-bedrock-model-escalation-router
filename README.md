# Intelligent, cost-aware model routing

*Cross-family model routing with verified escalation, for Amazon Bedrock, running on Amazon
Bedrock AgentCore.*

The router classifies each prompt by complexity, routes it to the right-sized model that can
handle the task, and escalates to a more capable model only when an independent judge scores
the answer below an acceptance bar.

> This is a prototype, not an AWS product. Use it as a reference implementation to adapt to your
> own workloads, models, and requirements.

## The problem
Without a routing layer, every prompt hits frontier-model pricing, whether the task requires
frontier capability or not. Most prompts in a real workload are routine — a status summary, a
short rewrite, a lookup, a well-scoped code change — and a low-cost model answers them
correctly. A minority are genuinely hard and deserve your most capable model. The cost
difference between model tiers ranges from 5x to 25x per million tokens, so sending everything
to the frontier model "to be safe" turns into unplanned budget exposure as workloads scale.

Amazon Bedrock offers many models through a single API, and Amazon Bedrock Intelligent Prompt
Routing can route between two models in the same family. Many organizations need more:
routing across model families, a quality check before a cheaper answer is accepted, and
governance over which models may be used.

## How it works
![Architecture: CloudFront and Cognito sign-in, a Streamlit chat UI on Fargate, the router agent on AgentCore Runtime with AgentCore Memory, three model tiers on Amazon Bedrock, Nova Micro for classify and judge, CloudWatch metrics and AgentCore Evaluations](docs/architecture.png)

Each request runs four small steps:
```
classify  — a low-cost helper model rates the prompt on 5 difficulty dimensions → score 0-10 → starting tier
answer    — the starting tier's model answers, with the conversation and shared documents in context
judge     — an independent low-cost model scores the answer from 0 to 1
escalate  — only if the score is below the acceptance bar: move up one tier and answer again
```
Escalation is the exception, not the rule: on a typical prompt the low-cost tier answers, the
judge accepts, and the request is done. Top-tier answers are never judged — there is nowhere
higher to go — so they stream as they are generated. Details:
**[docs/how-it-works.md](docs/how-it-works.md)**.

## Why it is different
- **Verified before accepted.** An independent judge checks every lower-tier answer before the
  user sees it, which is what makes it safe to start small.
- **Explainable routing, no training data.** The starting tier comes from five concrete
  difficulty ratings mapped to tiers in code — the same prompt lands on the same tier, and every
  route is explainable from its ratings.
- **Tiers are roles, not fixed models.** Assign any Bedrock model, across model families, to any
  tier and change it with configuration, not code.
- **Context survives model switches.** Conversation history and shared documents (PDF, DOCX,
  text) follow the conversation, not the model, so a turn answered by Claude Opus can be
  followed by one answered by Amazon Nova Pro without losing the thread. Follow-ups are re-rated
  with the conversation included.
- **Cost you can see.** Every request reports its cost, the models it used, and what it would
  have cost on the frontier model alone — on CloudWatch dashboards and in traffic reports.
- **Governance built in.** An approved model catalog acts as an allow-list, and a maximum
  escalation tier bounds spend.
- **Measured, not assumed.** Built-in evaluation with AgentCore Evaluations scores answer
  quality offline, without adding latency.

## Results
Results from an internal pilot — share of requests answered without the frontier model, cost
reduction, and where escalation spend goes — are described in the accompanying AWS blog post
*(link to be added at publication)*. Your results depend on your workload's mix of easy and
hard prompts; measure them with the included [evaluation tools](docs/how-it-works.md#evaluation).

## Quick start
**Prerequisites**
- An AWS account and credentials with permissions to deploy the components
  (see [DEPLOY.md](DEPLOY.md#permissions-the-deployer-needs-if-not-using-an-administrator-role)).
- Access to the Amazon Bedrock models you choose for each tier and for the helper model
  (defaults: Amazon Nova Pro, Claude Sonnet 4.6, Claude Opus 4.8, Amazon Nova Micro).
- AWS CLI v2 and Python 3.10+.
- For the hosted UI: Node.js 18+ and a running Docker daemon.

**Deploy**
```bash
scripts/deploy_agentcore.sh us-west-2     # the router agent (step 8 offers the hosted UI)
scripts/deploy_dashboard.sh us-west-2     # CloudWatch dashboards and the fail-open alarm
scripts/deploy_ui.sh us-west-2            # the hosted UI on its own, if skipped above
```
**Try it**
```bash
cd agent
../.venv/bin/agentcore invoke '{"prompt":"What is the capital of France?","session_id":"<a conversation id of 33+ characters>","actor_id":"me"}'
```
Full runbook, testing, and hosted UI sign-in: **[DEPLOY.md](DEPLOY.md)**.

## Use the router as a model endpoint (optional)
Applications and tools that speak the OpenAI Chat Completions API can call the router like any
model: set a base URL, an API key, and model `router`. The router picks the model for each
request exactly as it does for the hosted UI. An Amazon Bedrock AgentCore Gateway sits in front
of the router and accepts only signed-in users of the hosted UI's user pool (members of its
access group); the hosted UI is unchanged.

**Deploy** (after the router and the hosted UI)
```bash
scripts/deploy_gateway.sh us-west-2          # prints the base URL and the API client id
scripts/deploy_gateway.sh status us-west-2   # check it later
```

**Get an API key** — a user's access token, valid for 60 minutes. The helper opens the user
pool's sign-in page in your browser and prints the token:
```bash
.venv/bin/python scripts/get_api_token.py --pool-id <user pool id> --client-id <API client id> > .api-token
```
The sign-in page returns to `http://localhost:8976` on the machine running the helper. On a
remote development machine, forward that port to your browser's machine first (for example
`ssh -L 8976:localhost:8976 <host>`). Run the helper again for a new token.

**Test it**
```bash
BASE=<base URL printed by deploy_gateway.sh>    # ends in /inference/v1

# One answer (JSON)
curl -s "$BASE/chat/completions" -H "Authorization: Bearer $(cat .api-token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"router","messages":[{"role":"user","content":"What is the capital of France?"}]}'

# Streamed answer (Server-Sent Events)
curl -sN "$BASE/chat/completions" -H "Authorization: Bearer $(cat .api-token)" \
  -H "Content-Type: application/json" \
  -d '{"model":"router","stream":true,"messages":[{"role":"user","content":"Explain the CAP theorem."}]}'
```
With the OpenAI Python SDK (`pip install openai`):
```python
from openai import OpenAI

client = OpenAI(base_url="<base URL>", api_key=open(".api-token").read().strip())
r = client.chat.completions.create(
    model="router",
    messages=[{"role": "system", "content": "Answer in one sentence."},
              {"role": "user", "content": "What is the capital of France?"}])
print(r.choices[0].message.content)
print(r.model_extra["x_router"])   # which model answered, its tier, escalation path, cost
```
To check that sign-in is enforced, send a request without the `Authorization` header: it must
return `401`.

**Coding agents (Cline and other OpenAI-compatible tools)**
1. In the tool's settings, choose the **OpenAI Compatible** provider.
2. **Base URL:** the base URL printed by `deploy_gateway.sh` (ends in `/inference/v1`).
3. **API key:** a token from `scripts/get_api_token.py`. It is valid for 60 minutes; paste a new one
   when the tool reports `401`.
4. **Model ID:** `router` (the endpoint's model list returns only this model).
5. Keep `temperature` between 0 and 1 (the tool's default is fine).

The router rates each task you give the agent once, keeps that model through the agent's tool
steps, and checks the final answer. A task whose final answer falls short is re-asked on the next
tier, which re-sends the whole conversation to the stronger model: on long tasks that one step can
cost more than the rest of the task.

**What it supports**
- Fields: `model` (must be `router`), `messages`, `stream`, `stream_options.include_usage`,
  `user` (accepted, not used), `temperature` (0–1, applied to the answering model; the router's
  own classifier and judge keep their fixed settings), and for tool calling `tools` (function
  tools), `tool_choice` and `parallel_tool_calls` (`true` only). Any other field (for example
  `top_p`, `seed`) is rejected with a `400` that names it, rather than silently ignored.
- Tool calling (coding agents such as Cline): routed **per task**. The user's written request is
  rated once and picks the tier; the agent's tool loop stays on that model (the tier rides on the
  tool-call ids the router returns); only the final text answer is checked by the judge, and a weak
  one is re-asked on the next tier. Tool-call replies on lower tiers arrive whole, not token by
  token. Only tier models that passed a tool-use check are used for tool requests.
- Messages: `system` / `developer` messages are the application's instructions; the router's
  classifier, the answering model, and the judge all see them. `user` / `assistant` messages are
  the conversation, sent by the client each time (the router stores nothing for these requests).
  Text content only.
- Responses: standard `chat.completion` or `chat.completion.chunk` objects, `usage` counts the
  tokens of every model call the request made (classifier, judge, and each attempt), and an
  extra `x_router` object reports the routing.
- Request size: at most the smallest context window among the tiers the router can use, less
  that model's longest answer (289,760 tokens with the default tiers); a larger request gets
  `400 context_length_exceeded`.

**Limits to know**
- The API key expires after 60 minutes; clients that store a fixed key need a new token each hour.
- Request errors (`400`, `404`) return the standard OpenAI error. If a model fails while a
  non-streamed answer is being prepared (for example, throttling), the client receives a generic
  `424` from AgentCore instead of the error detail; streamed requests receive the detail as an
  error event. The router's logs record the cause.
- A judged answer is sent once the judge accepts it, as in the hosted UI; while it is prepared, a
  streamed response sends keep-alive comments.
- Tool calling: `parallel_tool_calls: false` and `tool_choice: "none"` after earlier tool calls are
  rejected (they cannot be honored); text content only (no images or file attachments).

**Remove it**: `scripts/deploy_gateway.sh destroy us-west-2` deletes only the model endpoint —
the gateway, its interceptor and roles, and the API app client (the router, the hosted UI, the
user pool and its users are kept). `scripts/destroy_all.sh` removes it too, as its first step.
Both use the ids the deploy recorded in `gateway/.deployed.json` and check each resource before
deleting anything.

## Tuning the router
Two settings decide most of what you spend:
- **The acceptance bar** (`CONFIDENCE_THRESHOLD`, default 0.70) — the judge's minimum score for
  accepting a lower-tier answer. Raise it and more answers escalate (quality and cost go up);
  lower it and more answers are accepted on the first attempt. Escalation is where savings
  leak, because each rejected attempt is paid for — **tune this first**.
- **The difficulty cut-points** (`TIER1_MAX_SCORE` / `TIER2_MAX_SCORE`, defaults 3 and 6) —
  where each prompt starts on the 0–10 scale. Raise them to start more prompts on lower tiers;
  lower them if too many answers escalate after starting low.

Change one setting at a time, and compare escalation rate, cost, and answer quality against
your baseline on the engineering dashboard and with the evaluation tools.

## Trade-offs to plan for
- **Judged answers don't stream.** A lower tier's answer is shown after the judge accepts it;
  top-tier answers stream live.
- **Rejected attempts are paid for.** An escalated request pays for every attempt plus the
  judge calls.
- **History costs tokens.** Every multi-turn application re-sends context each turn. Prompt
  caching lowers the cost of repeated context, but a cache belongs to one model and expires
  after a few minutes (5 by default).
- **Older turns are summarized.** Past 10 turns, the oldest are folded into a running summary;
  early details survive only as far as the summary captures them.
- **The judge is a model, too.** It can disagree with a human reviewer; check quality on a
  sample of your own prompts.

## When to use it — and alternatives
- **Amazon Bedrock Intelligent Prompt Routing** — a managed feature that routes between two
  models in the same family. Use it for intra-family optimization; this router adds
  cross-family tiers, configurable escalation depth, and a check on each lower-tier answer.
  The two are complementary.
- **AI gateways (for example, LiteLLM)** — multi-provider access, budgets, and caching. Their
  routing picks a deployment or a predicted tier, but does not check the answer before
  returning it. A gateway and this router can work together.

## Security
- **Private by default.** Only IAM principals granted `bedrock-agentcore:InvokeAgentRuntime`
  on the runtime ARN can call the router. For end users or non-AWS callers, configure an OAuth
  authorizer (Cognito/OIDC) and take the user id from the token, not the request.
- **Model endpoint (optional).** The AgentCore Gateway accepts only valid access tokens from the
  hosted UI's user pool and API app client. Its interceptor verifies each token again, applies
  the same access-group rule as the UI, sets the user identity and session from the token
  (replacing anything the client sends), and passes on only standard Chat Completions requests.
- **Hosted UI.** Amazon CloudFront is the only internet-facing component. Users sign in through
  Amazon Cognito at the edge, only members of an access group get in, the load balancer is
  internal, and the UI runs in private subnets.
- **Per-user attribution in Bedrock logs.** Every Bedrock call the router makes carries
  `requestMetadata`: `userId` (the user's email), `userSub` (the stable sign-in id), `sessionId`,
  `requestId` (matches the router's per-request record), `client` (`hosted-ui` / `model-api`),
  `requestedModel` (`router`), `step` (`classify`, `answer`, `judge`, `doc-card`, `summary`),
  `routeTier` (the answering model) and `attempt`. With Bedrock model invocation logging turned on,
  usage can be split by user there; without it, the labels go nowhere. The model never sees them.
  Set `REQUEST_METADATA=off` to send none.
- **Data.** Telemetry never contains prompt, answer, or document text. Conversation history is
  scoped to each user and session in AgentCore Memory and expires after three days by default.
- Before using the router with real users, complete your organization's security review, and
  consider Amazon Bedrock Guardrails for content filtering and protection against prompt
  injection aimed at the classifier and judge.

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for how to report security
issues.

## Cost and cleanup
- **Amazon Bedrock** model usage is billed per request and stops when traffic stops.
  AgentCore Runtime and Memory are billed by usage.
- **The hosted UI runs continuously** — a NAT gateway, an internal load balancer, and 1+ small
  Fargate tasks (roughly $60–90/month at minimum, region dependent), plus CloudFront and
  Lambda@Edge per request.
- **The model endpoint (optional)** is billed by usage: AgentCore Gateway requests and the
  interceptor's Lambda invocations; nothing runs while idle.

To remove everything (run from the folder you deployed from, with the same region):
```bash
scripts/destroy_all.sh <region> --dry-run   # show what would be deleted; deletes nothing
scripts/destroy_all.sh <region>             # delete (type DESTROY to confirm)
```
It removes the model endpoint (if deployed), the hosted UI stack, the dashboards and alarm, the AgentCore Memory (all stored
conversations), the Runtime and its execution role, and the related log groups (`KEEP_LOGS=1`
keeps the logs). A reused Cognito user pool is kept. AgentCore resources are found only by the
IDs the deploy recorded, never by name. If the UI stack fails on Lambda@Edge replicas, wait ~1 hour
and run it again. To remove only the hosted UI: `scripts/destroy_ui.sh <region>`.
Details: [DEPLOY.md → Teardown](DEPLOY.md#5-teardown).

## Reference

### Configuration
Everything has a working default. Override by setting env vars **before running the deploy
script** — it forwards them to the Runtime.

| Setting | Default | What it does |
|---|---|---|
| `TIER_1_MODEL` / `TIER_2_MODEL` / `TIER_3_MODEL` | Nova Pro / Sonnet 4.6 / Opus 4.8 | Bedrock model for each tier (must be in `MODEL_CATALOG`) |
| `HELPER_MODEL_ID` | Nova Micro | Model used by the classifier, judge, document cards, and summaries — keep it different from the tier models so the judge never grades its own answers |
| `TIER1_MAX_SCORE` / `TIER2_MAX_SCORE` | 3 / 6 | Difficulty cut-points on the 0-10 score |
| `CONFIDENCE_THRESHOLD` | 0.7 | Judge score below which the router escalates |
| `TRIVIAL_MAX_SCORE` | 1 | Prompts at or below this score are answered on Tier 1 with no judge call |
| `FAILOPEN_TIER` | 2 | Starting tier if the classifier is unavailable |
| `MAX_ESCALATION_TIER` | 3 | Highest tier a request may reach, by classification or escalation |
| `PER_REQUEST_BUDGET_CAP` | 1.00 | Optional safety rail (USD per request): stops further escalation once reached |
| `HISTORY_MAX_TURNS` | 10 | Recent turns kept in full before older ones are summarized |
| `COMPACTION_FOLD_TURNS` | 5 | Oldest turns folded into the session summary when the window fills |
| `SUMMARY_MAX_CHARS` | 2000 | Length cap of the session summary (~500 tokens) |
| `PROMPT_CACHE_TTL` | 5m | Prompt-cache lifetime for the answer call (`1h` on Claude models) |
| `ATTACHMENT_MAX_TOKENS` | 50000 | Extracted document text per turn, across all files |
| `ATTACHMENT_MAX_TOTAL_BYTES` | 10485760 | Raw upload size per turn, across all files |
| `REQUEST_METADATA` | on | Label every Bedrock call with `requestMetadata` (user, request, step, model) for Bedrock invocation logs; `off` sends no labels |

Example: `TIER_1_MODEL=us.amazon.nova-lite-v1:0 TIER2_MAX_SCORE=5 scripts/deploy_agentcore.sh us-west-2`

To make a model selectable, add it to `MODEL_CATALOG` in `agent/config.py` with its
per-1K-token prices. Prices are static list prices used for cost reporting only, never for
routing; check [Amazon Bedrock pricing](https://aws.amazon.com/bedrock/pricing/) for current
rates. For defense in depth, also limit the Runtime's IAM role to invoking only the models in
your catalog.

### Invoke API
Invoke with the AgentCore CLI (above) or boto3
`bedrock-agentcore.invoke_agent_runtime(agentRuntimeArn=..., runtimeSessionId=..., payload=...)`.
Payload: `{"prompt", "session_id", "actor_id", "attachments"?}`, where attachments are
`[{"name": "report.pdf", "data_b64": "<base64>"}]`.

The response streams event objects: `meta` (final model/tier, difficulty, score, ratings,
escalation path, documents in context), `status` (progress while a judged answer is prepared),
repeated `token`, and a final `done` (cost, tokens, latency, judge scores, estimated top-tier
cost), or `error`.

### Project layout
```
agent/
  agent.py        AgentCore Runtime entrypoint (routing, context assembly, streaming, memory wiring)
  memory.py       AgentCore Memory helper (turns, documents, session summary)
  attachments.py  attachment validation and text extraction (PDF, DOCX, text)
  model_api.py    OpenAI Chat Completions responses (JSON, SSE) and error mapping
  model_api_request.py  Chat Completions request check and size limit (also run by the gateway)
  telemetry.py    per-turn CloudWatch metrics (Embedded Metric Format)
  config.py       model catalog, tier assignments, routing, memory and caching settings
  prompts/        difficulty classifier + judge prompts and verdict parsing
gateway/          model endpoint: AgentCore Gateway interceptor (token check, identity, request check)
scripts/          deploy, dashboards, hosted UI, model endpoint and API token, user invites, teardown
eval/             evaluation runner, traffic reports, cases, synthetic fixtures, live checks
tests/            unit tests (no AWS calls): .venv/bin/python -m unittest discover -s tests
ui/               Streamlit chat UI and Cognito token verification
ui-infra/         CDK app for the hosted UI
docs/             architecture diagram and how-it-works detail
DEPLOY.md         step-by-step deploy and test runbook
```

## License
This library is licensed under the MIT-0 License. See the LICENSE file.
