# Deploy runbook — AgentCore Model Escalation Router

A single script deploys the router onto **Amazon Bedrock AgentCore Runtime** with
**AgentCore Memory** for multi-turn context. This runbook is for someone deploying it
into their own AWS account.

## Prerequisites
- **AWS account + credentials** able to create AgentCore, IAM roles, S3, and CloudWatch
  resources, and to call Bedrock (`aws sts get-caller-identity` should work).
- **Amazon Bedrock model access** enabled in the target region for the tier models —
  Nova Micro (helper), Nova Pro (Tier 1), Claude Sonnet (Tier 2), Claude Opus (Tier 3).
  Enable under Bedrock console → *Model access*.
- **AWS CLI** and **Python ≥ 3.10**.
- For the hosted UI (optional step 8): **Node.js 18+** and **Docker running** (builds the UI image).
- A region where AgentCore is available — **us-west-2** is what this was validated on. The hosted
  UI also places its Lambda@Edge sign-in functions in **us-east-1** (a CloudFront requirement).

## 1. Get the code
```bash
git clone git@ssh.gitlab.aws.dev:rskadiri/Ctrl-AI-Del.git
cd Ctrl-AI-Del
git checkout router-agentcore
cd router-service
```

## 2. Deploy
```bash
scripts/deploy_agentcore.sh us-west-2      # or: scripts/deploy_agentcore.sh --yes  (CI, no prompt)
```
The script runs checked, re-runnable steps: preflight → venv/deps → create/reuse
**Memory** → configure → **deploy to Runtime** → **grant the exec role Memory access** →
smoke test → **(optional) hosted UI**. It prints the **Runtime ARN** and **Memory id** at the end.
The AgentCore CLI it uses is installed into `router-service/.venv`.

**Optional — choose models / routing settings at deploy time.** Set any of these before
running the script (unset = defaults): `TIER_1_MODEL`, `TIER_2_MODEL`, `TIER_3_MODEL`,
`HELPER_MODEL_ID`, `TIER1_MAX_SCORE`, `TIER2_MAX_SCORE`, `CONFIDENCE_THRESHOLD`,
`TRIVIAL_MAX_SCORE`, `FAILOPEN_TIER`. Example:
```bash
TIER_1_MODEL=us.amazon.nova-lite-v1:0 scripts/deploy_agentcore.sh us-west-2
```
See the README's *Configuration* table for what each one does. Re-running the script
updates the same Runtime in place.

## 3. Test (context survives a model switch)
Two turns, **same `session_id`**:
```bash
cd agent
../.venv/bin/agentcore invoke '{"prompt":"What is the capital of France?","session_id":"test-1","actor_id":"colleague"}'
../.venv/bin/agentcore invoke '{"prompt":"Write a short security note on migrating that country to post-quantum cryptography.","session_id":"test-1","actor_id":"colleague"}'
```
**Pass:** turn 1 lands on **Tier 1 (Nova Pro)**; turn 2 starts on a **higher tier** (Tier 2 or 3)
**and references France** — memory carried the context across the model switch. Repeat
turn 2 with a **new `session_id`** → no prior context (isolation).

### Hosted UI (CloudFront + Cognito sign-in)
Step 8 of the deploy asks **"Deploy the hosted UI now?"** — answer **y**. Or run it any time:
```bash
cd ..    # router-service
scripts/deploy_ui.sh us-west-2
```
**Needs:** Node.js 18+ and **Docker running** (it builds the UI image).

The script asks whether to **reuse an existing Cognito user pool** (otherwise it creates one), whether to
**require MFA** (new pools), and the **email of the first user to invite**. It deploys the stack (~10-15
minutes the first time), invites the user, then **checks that an anonymous request is redirected to
sign-in** — it stops with an error if the UI is ever served without signing in.

Then:
1. Open the printed `https://xxxx.cloudfront.net` URL.
2. Sign in with the invited email and the temporary password Cognito emailed; set a new password.
3. Chat. Each answer's caption shows the model/tier, difficulty score (0-10) with its five ratings,
   escalation path, and cost. **New chat** starts a fresh session; **Sign out** is in the sidebar.

More users: `scripts/add_ui_user.sh <email>`. Remove only the UI: `scripts/destroy_ui.sh` (keeps a
reused pool). Remove everything: see [Teardown](#5-teardown).

### Model endpoint (optional; OpenAI-compatible clients)
Lets applications and tools that use the OpenAI Chat Completions API call the router with a base
URL, an API key, and model `router`. **Needs:** the router and the hosted UI deployed first (the
endpoint reuses the UI's user pool and access group, so the same users can use it).
```bash
scripts/deploy_gateway.sh us-west-2
```
The script checks that the router accepts the identity header the gateway sets, creates an API
app client in the UI's user pool, the interceptor Lambda and the roles, then the AgentCore Gateway.
It **checks that an anonymous request is refused (`401`) before connecting the gateway to the
router**, and again after; it stops with an error otherwise. It prints the **base URL** and the
**API client id**, and records the ids it created in `gateway/.deployed.json` (used by teardown).
Re-running it updates everything in place; re-run it after changing the router's tier models or
`MAX_ESCALATION_TIER`, so the gateway's request check uses the same size limit
(`scripts/deploy_gateway.sh status` reports whether they match).

Then, from `router-service/`:
1. Get an API key (a user's access token, valid 60 minutes; sign in in the browser):
   `.venv/bin/python scripts/get_api_token.py --pool-id <user pool id> --client-id <API client id> > .api-token`
   On a remote machine, first forward the sign-in callback port: `ssh -L 8976:localhost:8976 <host>`.
2. Send a request (more examples, streaming, and the SDK: README → *Use the router as a model endpoint*):
   ```bash
   curl -s <base URL>/chat/completions -H "Authorization: Bearer $(cat .api-token)" \
     -H "Content-Type: application/json" \
     -d '{"model":"router","messages":[{"role":"user","content":"What is the capital of France?"}]}'
   ```

**Pass:** the response is a `chat.completion` with `x_router.tier` 1; the same request without the
`Authorization` header returns `401`; a request with an unsupported field (for example
`"temperature":0.2`) returns `400 unsupported_parameter`. To compare routing with the Runtime path:
`.venv/bin/python eval/run_eval.py run --gateway`, then `eval/run_eval.py report <run-id> --compare <runtime-run-id>`.

Remove only the endpoint: `scripts/deploy_gateway.sh destroy us-west-2`.

## 4. Inspect (optional)
```bash
cd agent && ../.venv/bin/agentcore status
aws logs tail /aws/bedrock-agentcore/runtimes/<runtime-name>-DEFAULT --region us-west-2 --since 15m
```

## 5. Teardown
One script removes everything the deploy scripts created. Run it from the same folder you
deployed from, with the region you deployed to:
```bash
scripts/destroy_all.sh us-west-2 --dry-run   # show the plan; deletes nothing
scripts/destroy_all.sh us-west-2             # delete (type DESTROY to confirm)
```

What it removes, in order:

| Step | Removes |
|---|---|
| 1. Model endpoint | The AgentCore Gateway and its target, the interceptor Lambda, its two IAM roles, and the API app client in the UI's user pool (the pool, the UI's client and the users are kept). First, because the client lives in the UI's pool and the target calls the Runtime. Skipped if none was deployed. |
| 2. Hosted UI | The `RouterHostedUi` stack via `scripts/destroy_ui.sh`: CloudFront, Lambda@Edge, ALB, Fargate, VPC, and the Cognito user pool **only if the stack created it** (a reused pool is kept). It asks its own confirmation. |
| 3. Observability | The `ModelRouter` and `ModelRouter-Engineering` dashboards and the `ModelRouter-ClassifierFailOpen` alarm. |
| 4. Memory | The AgentCore Memory the Runtime uses, including all stored conversations. |
| 5. Runtime | `agentcore destroy`: the Runtime, its endpoint, code artifacts in S3, the CodeBuild project, and the execution role with its `RouterMemoryAccess` policy. |
| 6. Logs | The Runtime log groups, the interceptor's log group, and the Lambda log groups the UI stack leaves behind (Lambda@Edge replica logs in every region). Set `KEEP_LOGS=1` to keep them. |

Kept on purpose because they are shared: the CDK bootstrap stack, the AgentCore S3 sources
bucket, and the account-wide `aws/spans` log group.

**How the AgentCore resources are found.** They are not in a CloudFormation stack, so the script
uses only the IDs the deploy recorded, never a lookup by name:
- **Runtime:** the `agent_id` in `agent/.bedrock_agentcore.yaml`. Before deleting, the script checks
  that it belongs to the current account and region, is named `router`, and still uses the
  execution role recorded in that file. Any mismatch stops the script before anything is deleted.
- **Memory:** the `AGENTCORE_MEMORY_ID` set on that Runtime. It is deleted before the Runtime so
  its ID is never lost.
- **Execution role:** kept if another Runtime in the region uses it.
- **Model endpoint:** the ids `scripts/deploy_gateway.sh` recorded in `gateway/.deployed.json`.
  Before deleting, the script checks that each resource is in the current account and region and
  carries the project's tags, that the gateway still uses the recorded role, interceptor, app
  client and user pool, and that its target points at the recorded Runtime. Any mismatch stops
  the script before anything is deleted.

**If you used custom names at deploy time**, set the same `AGENT_NAME`, `UI_STACK_NAME` or
`DASHBOARD_NAME` when you run the teardown. On a fresh copy of the code (no
`agent/.bedrock_agentcore.yaml`), the Runtime is skipped; delete it in the console and pass
`MEMORY_ID=<id>` to remove the Memory. Without `gateway/.deployed.json`, the model endpoint is
skipped; pass `GATEWAY_ID=<id>` to remove it (its other resources are taken from the gateway and
checked the same way).

**If the UI stack fails on the Lambda@Edge functions**, CloudFront hasn't released their replicas
yet. The script still removes everything else and says the UI is not finished. Wait ~1 hour
(sometimes longer) and run `scripts/destroy_all.sh <region>` again; it skips what is already gone.

To remove only the hosted UI and keep the agent: `scripts/destroy_ui.sh <region>`. To remove only
the model endpoint: `scripts/deploy_gateway.sh destroy <region>`.

## Who can invoke it
Inbound auth is **IAM** by default: a caller needs `bedrock-agentcore:InvokeAgentRuntime`
on the runtime ARN. Grant it only to allowed roles/users (least privilege). For
end-users or non-AWS callers, re-run `agentcore configure` with an OAuth authorizer
(Cognito/OIDC) and callers present a JWT instead. See README for details.

The optional **model endpoint** is the paved path for end users: the AgentCore Gateway accepts
only access tokens from the hosted UI's user pool and its API app client; its interceptor verifies
each token again, applies the UI's access-group rule, and sets the user identity from the token.
Only the gateway's role can invoke the Runtime on those users' behalf.

## Permissions the deployer needs (if not using an administrator role)
Each deploy step needs only the permissions below, limited to the router's own resources.

**Agent** (`scripts/deploy_agentcore.sh`)
- **AgentCore:** create, update and read the router's Runtime and its Memory, and invoke the
  Runtime once for the smoke test — limited to the router's Runtime and Memory.
- **IAM:** create the Runtime's execution role, attach its inline Memory-access policy, and pass
  that role to AgentCore — limited to roles named `AmazonBedrockAgentCoreSDKRuntime-<region>-*`.
- **S3:** create the toolkit's deployment bucket and upload the code package — limited to that bucket.
- **CloudWatch Logs:** create and read the Runtime's log group — limited to
  `/aws/bedrock-agentcore/runtimes/<runtime-id>-*`.
- **Tracing (X-Ray):** set up trace delivery for the Runtime (needed for AgentCore Observability
  and Evaluations).
- **Bedrock:** invoke the configured tier and helper models — limited to those model IDs.

**Dashboards and alarm** (`scripts/deploy_dashboard.sh`)
- **CloudWatch:** create or update the `ModelRouter` and `ModelRouter-Engineering` dashboards and
  the `ModelRouter-ClassifierFailOpen` alarm; read the Runtime's log group and, optionally, set its
  retention period.

**Hosted UI** (`scripts/deploy_ui.sh`, AWS CDK)
- Deploys one CloudFormation stack: VPC, Fargate service, internal load balancer, CloudFront,
  Lambda@Edge (in us-east-1), and Cognito.
- Recommended: use the AWS CDK bootstrap roles. The deployer then needs only permission to assume
  them; CloudFormation creates the resources with those roles, so the person deploying does not need
  broad permissions on each service.

**Model endpoint** (`scripts/deploy_gateway.sh`)
- **AgentCore:** create, update, read and tag the gateway and its target; read the router's Runtime
  (its identity-header setting and tier settings) — limited to gateways named `router-gw*` and the
  router's Runtime.
- **IAM:** create, tag and update the gateway role and the interceptor role and their inline
  policies, and pass them to AgentCore and Lambda — limited to roles named `router-gw-*`.
- **Lambda:** create, update, read and tag the interceptor function — limited to `router-gw-interceptor`.
- **Cognito:** list, create, update and describe app clients in the UI's user pool — limited to that pool.
  The interceptor's own role may read users (`AdminGetUser`) in that pool only, to label requests
  with the signed-in user's email.

**Teardown** (`scripts/destroy_all.sh`)
- **Model endpoint:** read the recorded resources and their tags, and delete the gateway target,
  the gateway, the interceptor function, the two `router-gw-*` roles and their inline policies, the
  API app client in the UI's pool, and the interceptor's log group.
- **AgentCore:** read, list and delete the router's Runtime and Memory.
- **IAM:** delete the execution role's inline policy and the role — limited to roles named
  `AmazonBedrockAgentCoreSDKRuntime-<region>-*`.
- **S3 and CodeBuild:** delete the router's code artifacts and its CodeBuild project, if any.
- **CloudWatch:** delete the two dashboards and the alarm; describe and delete the Runtime and
  UI Lambda log groups (in every region, for Lambda@Edge replica logs). **EC2:** `DescribeRegions`.
- **CloudFormation:** delete the `RouterHostedUi` stack (with the CDK bootstrap roles, as for deploy).

**Callers of the router** need only permission to invoke the Runtime (`InvokeAgentRuntime`) on its ARN.
