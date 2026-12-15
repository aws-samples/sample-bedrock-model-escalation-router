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
