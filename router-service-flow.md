# Router Service — Classification, Routing & Tier Selection Flow

How the AgentCore-hosted Model Escalation Router decides which model answers each
turn. This is a **code-grounded** walkthrough of the deployed `router-service/`
implementation (`agent/agent.py`, `agent/memory.py`, `agent/config.py`,
`agent/prompts/`), not the aspirational design. Where behavior is a consequence of a
specific line, the file/function is named.

> Scope note: this documents what the code **does today**. Planned changes
> (context compaction, floor-latching, acting on `topic_changed`, governance) live in
> the *Enhancements / Improvements* sections of `SPEC.md` and `DESIGN.md`.

---

## The three model roles

All three run on Amazon Bedrock (`config.py: MODEL_CATALOG`, `DEFAULT_TIER_MODELS`):

| Role | Default model | Used for |
|------|---------------|----------|
| Helper | Nova Micro (`HELPER_MODEL_ID`) | classify + judge (never answers) |
| Tier 1 (efficient) | Nova Pro | first attempt for easy prompts |
| Tier 2 (mid) | Claude Sonnet 4.6 | reached by escalation |
| Tier 3 (capable / ceiling) | Claude Opus 4.8 | hard prompts / last resort |

Tiers are roles, not fixed models — any catalog model can fill any tier via
`TIER_1/2/3_MODEL` env (`config.py: build_tiers`).

Key routing knobs (`config.py`): `CONFIDENCE_THRESHOLD=0.7`, `MAX_ESCALATION_TIER=3`,
`PER_REQUEST_BUDGET_CAP=1.00`, `BASE_THRESHOLD=0.5`, `THRESHOLD_STEP=0.1`,
`HISTORY_MAX_TURNS=10`.

---

## Per-turn pipeline (entry: `run_turn` → `route_events`)

Each turn runs this sequence. `run_turn` loads history from Memory, calls
`route_events`, then appends the exchange back to Memory.

```
turn: {prompt, session_id, actor_id}
│
├─ 1. LOAD HISTORY   memory.get_history(actor_id, session_id)   → last ≤10 turns (≤20 events)
│
├─ 2. CLASSIFY (raw) classify(prompt)  → verdict v {p_solve, capability_boundary,
│                                                    primary_rule, needs_history, topic_changed}
│
├─ 3. TWO-PHASE      if v.needs_history AND history:            → re-classify on
│      (conditional)     classify(_contextualize(history, prompt))   contextualized prompt
│
├─ 4. STARTING TIER  ladder: threshold = BASE + steps(boundary)*STEP
│                    current = 1 if p_solve >= threshold else ceiling(=3)
│
├─ 5. ANSWER+JUDGE   loop from current up to ceiling (see below)
│                    (answer model always gets injected history via memory.to_messages)
│
└─ 6. PERSIST        memory.append_turn(user) ; memory.append_turn(assistant)
```

### Step 1 — Load history (`memory.get_history`)
- Returns this session's turns as `[{role, text}]`, oldest→newest.
- **Bounded window:** `list_events(maxResults=HISTORY_MAX_TURNS*2)` then `turns[-max_turns*2:]`
  → at most ~10 exchanges (20 events). Older turns are **not** returned.
- Empty on a new `session_id`, when `AGENTCORE_MEMORY_ID` is unset, or on any error
  (router then runs single-turn for that call).

### Step 2 — Classify the raw prompt (`classify` → `capability_classifier.parse_verdict`)
- The helper model forecasts `p_solve` (probability the **Tier-1** model answers the
  whole prompt correctly on its own) plus a `capability_boundary`
  (`supported | uncertain | unsupported | unmatched`) and two conversational flags
  (`needs_history`, `topic_changed`).
- The classifier sees **only the current prompt** — never the history.
- Fail-open: on call/parse/validation failure the verdict is `None`.

### Step 3 — Two-phase re-classify (only sometimes)
Condition (`route_events`): `if v is not None and v.get("needs_history") and history:`
- **Both** must hold — the model flagged the turn as referential **and** there is prior
  history. If either is false, this step is skipped.
- When it runs, it re-classifies `_contextualize(history, prompt)` and, if that verdict
  parses, **replaces** `v` and sets `reclassified=True`.
- `_contextualize` uses **`history[-4:]`** (last 4 turns), each truncated to 500 chars,
  formatted as `User:/Assistant:` lines + the new prompt. So the classifier's context
  is the **most recent 4 turns**, not a topic-selected subset.

### Step 4 — Starting-tier ladder (`route_events`)
```python
steps     = boundary_steps(boundary)      # supported 0, uncertain/unmatched 1, unsupported 2
threshold = BASE_THRESHOLD + steps * THRESHOLD_STEP     # 0.5 + steps*0.1
current   = 1 if p_solve >= threshold else ceiling      # ceiling = min(MAX_ESCALATION_TIER, len(tiers)) = 3
```
- A **less-supported** boundary raises the bar the Tier-1 model must clear, so harder
  prompts start higher.
- If the verdict is `None` (classifier failed): `current = ceiling`, `boundary =
  "classify_failed"`, `p_solve = None` — **fail-open to the top tier** (quality-safe).

### Step 5 — Answer → judge → escalate (`route_events` while-loop)
Loop from `current` up to `ceiling`:

- **If the current tier IS the ceiling (Tier 3):** stream the answer live
  (`converse_stream`), **skip the judge** (can't escalate further), emit `done`, return.
- **If the current tier is below the ceiling:** generate **buffered** (`answer_buffered`),
  then `judge(prompt, answer)`. Accept when:
  ```python
  accept = (jv is None) or (jv["score"] >= CONFIDENCE_THRESHOLD) or (total_cost >= PER_REQUEST_BUDGET_CAP)
  ```
  - `jv is None` → judge failed → **fail-open to accept** (a judge outage must not
    inflate every request to the top tier).
  - score ≥ 0.7 → good enough, accept.
  - cost ≥ per-request cap → circuit breaker, stop escalating.
  - Otherwise `current += 1` and loop (escalate one tier).
- On accept, the buffered answer is emitted in `token` chunks; on the ceiling path it is
  streamed live.

**Who sees history:** the **classifier** sees only the current turn (step 2) or the last
4 turns (step 3); the **judge** sees only `prompt + candidate answer`; the **answer
model** always receives the injected history via `memory.to_messages(history, prompt)`
(`answer_buffered` / `converse_stream`) — **unconditionally**, regardless of
`needs_history`. This is what preserves context across a model/tier switch.

### Step 6 — Persist (`run_turn`)
After streaming, `run_turn` appends the user prompt and the assembled assistant answer
to Memory (`append_turn`), so the next turn — on **any** tier/model — can load them.

---

## Worked example: 3 unrelated questions, then Q4 follows up on Q1

All four turns share one `session_id` (the UI only changes it on "New chat"), so
`get_history` returns the running session — relatedness is **not** used to partition it.

| Turn | History at classify | Raw classify | Re-classify? (`needs_history AND history`) | Tier basis | History injected into ANSWER |
|------|--------------------|-------------|--------------------------------------------|-----------|------------------------------|
| **Q1** | empty | yes | No — history empty | Q1 `p_solve` | none (just the prompt) |
| **Q2** (unrelated) | Q1,A1 | yes | No — `needs_history` false | Q2 `p_solve` alone | **Yes** — Q1,A1 injected unconditionally |
| **Q3** (unrelated) | Q1..A2 | yes | No | Q3 `p_solve` alone | **Yes** — Q1..A2 |
| **Q4** (follow-up to Q1) | Q1..A3 | yes | **Yes** — `needs_history` true → re-classify on `history[-4:]`+Q4 | contextualized `p_solve` | **Yes** — full window (≤10 turns) |

**Precise consequences, from the code:**
1. **Classification is per-question for Q1–Q3** (each routed on its own `p_solve`), which
   is correct — an unrelated later question is not mis-scored by earlier ones.
2. **The answer model still gets the whole running history on every turn** — Q2/Q3
   answers are generated with prior unrelated context in the window (extra input tokens,
   possible mild bleed) because `to_messages` is not gated on `needs_history`.
3. **`topic_changed` is detected but never acted on** — `route_events` doesn't read it.
   There is no floor reset and no context drop between the unrelated turns.
4. **Q4's re-classification may miss Q1.** `_contextualize` uses `history[-4:]` (the most
   recent turns), so after three unrelated questions Q1/A1 have scrolled out of the
   classifier's 4-turn window — the *classifier* may score Q4 against the recent
   unrelated turns, while the *answer* model still sees Q1 (full ≤10-turn window) and can
   resolve the reference. Classifier context window (4) < answer context window (10).

---

## Memory window behavior (why it matters at length)

- The injected context is **clamped to ~10 turns** at both fetch (`maxResults`) and
  trim (`turns[-20:]`). So per-turn token cost is roughly **flat**, not growing with
  session length — a 100-question session does **not** overflow the model context.
- **But** a reference older than ~10 turns back is **silently dropped** — e.g. at Q12 a
  follow-up to Q1 will find Q1 already outside the window, so the answer model no longer
  sees it. There is **no summarization** to preserve older meaning (planned — see the
  Enhancements sections of `SPEC.md`/`DESIGN.md`).
- Server-side, `create_event` is called every turn and **nothing is deleted or TTL'd**
  in this code; only the last 20 events are ever read back. Any AgentCore-side per-session
  storage/retention limits are **not handled here** (open item).

---

## Fail-open summary (all in `agent.py` / `memory.py`)

| Component fails | Behavior |
|-----------------|----------|
| Classifier (call/parse) | start at the **ceiling tier** (quality-safe); `boundary="classify_failed"` |
| Two-phase re-classify | keep the raw-prompt verdict (only replaces `v` if the re-classify parses) |
| Judge (call/parse) | **accept** the current answer (don't inflate cost to the top tier) |
| Memory (`get_history`/`append_turn`) | run **stateless** for that call (empty history / no-op append) |
| Bedrock throttling | retry with exponential backoff + jitter (`_retry`, `_RETRYABLE`) |

---

## What this flow does NOT do today (pointers, not behavior)
- No **context compaction/summarization** — plain fixed recency window.
- No **floor-latching / skip-reclassify** — every turn re-classifies (raw always;
  contextualized when referential).
- No action on **`topic_changed`** — parsed, not used; no reset, no context drop.
- No **governance** — no cumulative budgets, enforcement ladder, or attribution
  (only the per-request cost circuit breaker exists).

These are tracked as dated items in the *Enhancements / Improvements* sections of
`SPEC.md` and `DESIGN.md`.
