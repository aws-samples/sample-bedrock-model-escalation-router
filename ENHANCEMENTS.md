# Enhancements — Tracker

Lists the enhancements being implemented in `router-service/`. Tracker only — every item
comes from `DESIGN.md` §13 (*Enhancements / Improvements*), which holds the design.

- **Baseline:** commit `e3f321c` (branch `router-agentcore`)
- **Development branch:** `router-agentcore-dev`

| ID | Enhancement (DESIGN.md §13) | Status |
|----|-----------------------------|--------|
| E9 | File / document attachments as router input | in-progress — steps 1–6 implemented, unit-tested; end-to-end test in progress |
| E11 | Routing observability (metrics + dashboard) | done — per-turn metrics, executive/operations + engineering dashboards, fail-open alarm (refinements later) |
| E10 | Routing evaluation set | in-progress — case set, runner, AgentCore LLM-as-a-Judge scoring, HTML report; baseline run 20261026-232752 |
| E12 | Automated evaluation and business-value reporting | in-progress — phase 1 (traffic evaluation, on demand) built |
| E6 | Follow-up classification: rate the new message's own request | done — deployed, verified before/after (commit 84ab5c1) |
| E13 | Usage by team / role (showback) on dashboards and reports | designed — per-user dashboard tables added (uncommitted) |
| E14 | Prompt caching for repeated context | phase 1 deployed (2026-11-15) — live-verified on all tiers; uncommitted. Long-session cost limit → E15 |
| E15 | Append-only context assembly (documents, history, caching as one design) | deployed (2026-11-16, option B) — verified vs. baseline; post-deploy AgentCore scoring in progress; uncommitted |
| E18 | Tool calling through the model endpoint (coding agents) | deployed (2026-12-15; router v37, gateway) — per-task routing (rate the user's request, keep the model through the tool loop, judge only the final answer, escalate the task up); `temperature` honored, model list served; agent-task eval 17 tasks, 0 errors, 0 under-routed, ~35% saving; Cline live-verified (~52% saving; one escalation was a justified fix of a wrong answer); E10 no drift; 238 tests; uncommitted |
| E17 | Per-request attribution on every Bedrock call (`requestMetadata`) | deployed (2026-12-14; router v34, gateway, hosted UI) — labels on every Bedrock call (user email, stable id, session, request, client, step, model, attempt); 204 tests; live-verified in Bedrock invocation logs on both paths (email looked up for API tokens; forged header replaced); E10 99 turns, 0 errors, 0 under-routed; uncommitted |
| E16 | Standard model endpoint (OpenAI-compatible) through AgentCore Gateway | phase 1 deployed (2026-12-11/12; router v33, gateway `router-gw`) — live-verified with the OpenAI SDK (JSON, streaming, identity, errors, 104–127 s requests); UI path regression-checked (E10); teardown in `destroy_all.sh`; uncommitted. Next: routing comparison through the gateway (`run_eval.py run --gateway`); phase 2 (Anthropic Messages, client credentials) |
