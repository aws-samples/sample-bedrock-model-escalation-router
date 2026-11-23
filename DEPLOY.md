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

More users: `scripts/add_ui_user.sh <email>`. Teardown: `scripts/destroy_ui.sh` (keeps a reused pool).

## 4. Inspect (optional)
```bash
cd agent && ../.venv/bin/agentcore status
aws logs tail /aws/bedrock-agentcore/runtimes/<runtime-name>-DEFAULT --region us-west-2 --since 15m
```

## 5. Teardown
```bash
scripts/destroy_ui.sh              # hosted UI, if deployed (keeps a reused user pool)
cd agent && ../.venv/bin/agentcore destroy
# then delete the Memory resource (Bedrock AgentCore console, or DeleteMemory API)
```
If `destroy_ui.sh` fails on the Lambda@Edge functions, CloudFront hasn't released their replicas
yet — wait ~1 hour and run it again.

## Who can invoke it
Inbound auth is **IAM** by default: a caller needs `bedrock-agentcore:InvokeAgentRuntime`
on the runtime ARN. Grant it only to allowed roles/users (least privilege). For
end-users or non-AWS callers, re-run `agentcore configure` with an OAuth authorizer
(Cognito/OIDC) and callers present a JWT instead. See README for details.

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

**Callers of the router** need only permission to invoke the Runtime (`InvokeAgentRuntime`) on its ARN.
