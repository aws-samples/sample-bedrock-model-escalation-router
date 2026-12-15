# How it works

Detailed mechanics of the router. For an overview, see the [README](../README.md).

- [Choosing the starting tier](#choosing-the-starting-tier)
- [When the judge runs](#when-the-judge-runs)
- [Conversations and follow-ups](#conversations-and-follow-ups)
- [Document attachments](#document-attachments)
- [Prompt caching](#prompt-caching)
- [Observability](#observability)
- [Evaluation](#evaluation)
- [Fail-open behavior](#fail-open-behavior)

## Choosing the starting tier
The classifier (Amazon Nova Micro, `temperature=0`) does **not** guess a probability or
pick a model. It rates five concrete properties of the prompt, each **0, 1, or 2**:

| Dimension | 0 | 1 | 2 |
|---|---|---|---|
| **Reasoning** | recall / lookup | a few straightforward steps | deep, multi-step, novel, trade-offs |
| **Expertise** | general knowledge | professional / technical | specialist / expert |
| **Precision** | approximate is fine | should be correct | exactness is the point (code, math, compliance) |
| **Scope** | short answer | multi-part / moderate | large deliverable (plan, design, long doc) |
| **Constraints** | one clear request | a few requirements | many interacting requirements |

Code sums the ratings and maps the **0-10 score** to a tier:

| Score | Starting tier | Default model |
|---|---|---|
| 0–3 | Tier 1 — efficient | Amazon Nova Pro |
| 4–6 | Tier 2 — mid | Claude Sonnet 4.6 |
| 7–10 | Tier 3 — frontier | Claude Opus 4.8 |

Because the ratings are concrete and the mapping is code, the same prompt lands on the same
tier, every route is explainable from its ratings, and it works for any domain with no
example prompts or customer training data. Prompts that score exactly on a cut-point (3/4 or
6/7) can occasionally land on either neighboring tier between runs; either tier is
acceptable and the judge escalates if needed.

## When the judge runs
The judge (the helper model, never the model that wrote the answer) scores a lower tier's
answer from 0 to 1 against the request. Below the acceptance bar (`CONFIDENCE_THRESHOLD`,
0.7), the router escalates one tier, answers again, and judges again. The judge runs only
where its verdict can change the outcome:
- **Trivial prompts** (score 0–1: greetings, statements, one-line lookups) skip the judge and
  stream straight from Tier 1 — unless a document is being worked on, where faithfulness to
  the document still needs checking.
- **Top-tier answers** are never judged: there is nowhere higher to escalate, so the answer
  streams as it is generated — whether the prompt started on Tier 3 or escalated to it.
- **Lower-tier answers** are generated in full, judged, and then shown, so they appear after
  the check rather than word by word. The UI shows progress while this happens.

Answer quality on every tier, Tier 3 included, is measured offline by AgentCore Evaluations
(see [Evaluation](#evaluation)) without adding anything to the request path.

## Conversations and follow-ups
On a follow-up turn ("go deeper on that", "fix it", "what did I just say?"), the router
re-rates the prompt **with the conversation included**, and gives the judge that context too —
so a short follow-up is routed on its real difficulty, not its raw text. The rating covers the
work the new message asks for, without inheriting the previous request's difficulty: "thanks"
after a complex analysis still rates as trivial. Follow-ups are detected by the classifier
plus a deterministic back-reference check.

The answer model receives the conversation **as it happened**, in a fixed order:
1. The **session documents** — every document shared in the conversation, in upload order.
2. A **summary of older turns**, once the conversation is long enough to have one.
3. The **recent turns**, in full.
4. The **latest message**, exactly as typed (on an upload turn, with its `[Attached: …]` marker).

Each turn only adds to the end. Nothing is re-inserted next to the latest message, so a short
reply such as "ok" or "yes" is read against the previous answer — and the repeated part of
the prompt can be served from the prompt cache.

**Long conversations.** When the conversation reaches `HISTORY_MAX_TURNS` (10), its oldest
`COMPACTION_FOLD_TURNS` (5) turns are folded into a running summary by the helper model. The
fold runs after the turn has been answered and saved, so it adds no delay to the response.
Details from early turns survive only as far as the summary captures them.

Conversation history lives in AgentCore Memory, scoped `actorId` (user) + `sessionId`
(conversation). History, documents, and the summary are read in parallel on each turn.

## Document attachments
A turn can carry files: **PDF, DOCX, and UTF-8 text** (`.txt`, `.md`, `.csv`, `.json`, …).
Each is converted to plain text, so any model on any tier can read it.
- Documents are stored in AgentCore Memory separately from conversation turns, so they never
  scroll out of the window. A helper model writes a short summary card for each.
- Every turn gives the answer model the session's documents in full while they fit
  `ATTACHMENT_MAX_TOKENS` (50,000 tokens, sized for the smallest context window in the
  catalog); beyond that, the oldest documents are given as their summary cards.
- Token counts are estimated conservatively, because models count tokens differently.
- An upload over the limits, of an unsupported type, or without extractable text (for example
  a scanned PDF) is rejected with a clear message — never silently cut.
- DOCX files are parsed with `defusedxml`, which rejects DTDs and entity declarations (XXE and
  "billion laughs" attacks). Zip archives are checked for expansion size and ratio before
  parsing.

## Prompt caching
The answer call uses **Amazon Bedrock prompt caching**. Cache points sit after the session
documents and after the prior conversation, so later turns on the same model re-read that
context at the model's lower cache-read price and with a faster first response.
- A cache belongs to one model. The first turn a model sees in a session reads the context at
  the normal price; later turns on that model within the cache lifetime are served from the
  cache. The router never prefers or avoids a model because its cache is warm.
- The lifetime is Bedrock's default 5 minutes (`PROMPT_CACHE_TTL`; `1h` on Claude models).
- Models without explicit caching in `PROMPT_CACHE` (`agent/config.py`) get no cache points.
  Amazon Nova caches at most 20K tokens of prefix; longer prefixes get no cache point.
- Cache use is reported per request (`CacheReadTokens`, `CacheWriteTokens`) and priced into the
  request's cost.

## Observability
The agent writes one CloudWatch Embedded Metric Format line per turn (namespace
`ModelRouter`); `scripts/deploy_dashboard.sh` builds two dashboards and one alarm from it:
- **`ModelRouter`** — executive and operations view: requests, spend, estimated savings against
  sending every request to the top tier, model mix, cost per request, health events, latency.
- **`ModelRouter-Engineering`** — routing internals: starting vs. answering model, escalation
  rate, judge scores, tokens (including prompt-cache reads and writes), token consumption by
  user, and recent requests for drill-down.
- **`ModelRouter-ClassifierFailOpen`** alarm — fires when too many turns start on the fallback
  tier because the classifier is failing. Set `ALARM_SNS_TOPIC_ARN` to be notified.

Metrics never contain prompt, answer, or document text. User and session ids are log
properties for drill-down, not metric dimensions. *Estimated savings* prices each final answer
at the top tier; it is an estimate, since a different model would write a different-length
answer.

## Evaluation
`eval/run_eval.py` measures routing and answer quality (run from `router-service/`):
```bash
.venv/bin/python eval/run_eval.py run [--runs N] [--only ID,ID] [--local]   # send the cases to the Runtime
.venv/bin/python eval/run_eval.py score <run-id>                           # add AgentCore Evaluations scores
.venv/bin/python eval/run_eval.py traffic [--since 24h]                    # evaluate real sessions from a time window
.venv/bin/python eval/run_eval.py report <run-id> [--compare <older-run>]  # rebuild a report / diff two runs
```
- **Routing accuracy** — did each turn start on the expected tier (labels in `eval/cases/`).
- **Answer quality** — AgentCore Evaluations built-in judges (Correctness, Helpfulness), scored
  offline from the session traces.
- **Traffic reports** — cost, estimated savings, model mix, escalations, latency, and quality on
  real sessions, plus an executive summary.

Runs make real Bedrock calls and write to `eval/results/` (excluded from git: traffic reports
contain user identifiers). Score a run a few minutes after it finishes, once its traces have
reached CloudWatch. `--local` runs the working copy's code without deploying (routing and
cost only; no traces, so no quality scores).

## Fail-open behavior
Helpers are optimizations, never single points of failure:
- **Classifier** unavailable or unparseable (after one retry) → start on **Tier 2**.
- **Judge** unavailable or unparseable (after one retry) → accept the current answer.
- **Memory** unavailable → run stateless (single-turn).
- **Session summary** fails → keep the plain window of recent turns for that turn.
- **Document card** fails → use the document's opening excerpt as its card.
- **Rejected attachment** → the turn returns a clear error message; nothing is stored.

A helper hiccup degrades routing, never the user's request. Bedrock calls retry with backoff
on throttling.
