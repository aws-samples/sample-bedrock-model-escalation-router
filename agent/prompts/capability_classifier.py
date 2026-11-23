"""Difficulty classifier for the Model Escalation Router — rubric scoring.

Instead of asking a model to invent a calibrated probability (which LLMs do
inconsistently), the classifier rates the prompt on FIVE fixed, concrete
dimensions, each 0 / 1 / 2. Code — not the model — turns the total into a tier:

    total 0-3  → Tier 1 (efficient)
    total 4-6  → Tier 2 (mid)
    total 7-10 → Tier 3 (frontier)

Why this works without customer examples or tuning data:
  - Each dimension is a concrete, observable property of the prompt, so the same
    prompt gets the same ratings (consistency), and it generalizes to any domain.
  - The decision is transparent: every route can be explained by its ratings.
  - Tier 2 is a first-class outcome, not reachable only via escalation.

The classifier also reports `needs_history` / `topic_changed` for multi-turn routing.
On document turns (E9) it adds DOC_RULES and reports `doc_task`.

Interface (consumed by agent.py):
    SYSTEM_PROMPT, SCHEMA_INSTRUCTION
    DOC_RULES, DOC_SCHEMA_INSTRUCTION, DOC_TASKS        (document turns only)
    parse_verdict(text) -> verdict dict | None   (never raises; None → fail open)
    tier_for(verdict, num_tiers=3) -> int
"""

from __future__ import annotations

import json
import os
import re

DIMENSIONS = ("reasoning", "expertise", "precision", "scope", "constraints")

# Tier cut-points on the 0-10 total (inclusive upper bounds for Tier 1 and Tier 2).
# Override via env for tuning without code changes.
TIER1_MAX = int(os.getenv("TIER1_MAX_SCORE", "3"))
TIER2_MAX = int(os.getenv("TIER2_MAX_SCORE", "6"))

SYSTEM_PROMPT = """You are the difficulty rater for a model router. You read a user prompt and rate how demanding it is to answer WELL, on five fixed dimensions. You do not answer the prompt and you do not choose a model.

Rate each dimension 0, 1, or 2 using ONLY the definitions below. Judge what a complete, correct answer to this exact prompt requires — not how long or impressive-sounding the prompt is.

reasoning — how much thinking a correct answer needs
  0 = recall, lookup, or direct restatement; no real reasoning
  1 = a few straightforward steps, a simple comparison, or routine explanation
  2 = deep multi-step reasoning, novel problem solving, trade-off analysis, or debugging

expertise — the knowledge level required
  0 = general knowledge any educated adult has
  1 = professional or technical knowledge in a field
  2 = specialist / expert-level knowledge (advanced security, law, medicine, research, niche systems)

precision — how costly small mistakes are
  0 = approximate or stylistic; minor errors are harmless
  1 = should be correct, but small slips are recoverable
  2 = exactness is the point: working code, math, formal logic, compliance, safety, or high-stakes advice

scope — the size of the deliverable
  0 = a short answer (a sentence to a short paragraph)
  1 = a multi-part answer or a moderate piece of work (a function, a short explanation with examples)
  2 = a large deliverable: a plan, design, architecture, long document, or multi-component solution

constraints — how many requirements must be satisfied at once
  0 = one clear request
  1 = a few requirements or some ambiguity to resolve
  2 = many interacting requirements, edge cases, or conditions that must all hold

Calibration rules:
  - Casual statements, greetings, thanks, and small talk are 0 on every dimension.
  - Do not inflate ratings because a topic sounds technical; a simple definition of a technical term is reasoning 0, expertise 0-1, scope 0.
  - Rate the request as written. If it is a follow-up and the conversation is provided, rate the follow-up in that context.

Also report two booleans about conversation:
  needs_history — true if the prompt refers to or depends on earlier conversation ("that", "it", "the previous topic", "continue", a pronoun with no antecedent in the prompt). A self-contained prompt is false.
  topic_changed — true if the prompt is clearly unrelated to the recent conversation.

Return exactly one JSON object matching the schema supplied with the request. No markdown, no commentary."""

RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": list(DIMENSIONS) + ["needs_history", "topic_changed"],
    "properties": {
        **{d: {"type": "integer", "enum": [0, 1, 2]} for d in DIMENSIONS},
        "needs_history": {"type": "boolean"},
        "topic_changed": {"type": "boolean"},
    },
}

SCHEMA_INSTRUCTION = (
    "Return exactly one JSON object matching this JSON schema:\n"
    + json.dumps(RESPONSE_SCHEMA, indent=2)
)

# --- Document requests (E9) ---------------------------------------------------
# Used only when documents are attached or were shared earlier in the session, so the
# baseline prompt above is unchanged for ordinary turns. Task type drives the ratings;
# document length never does.
DOC_TASKS = ("summarize", "qa", "extract", "transform", "analyze", "compare", "other")

DOC_RULES = """Document requests — the request includes document(s), listed after the user's message with a short opening excerpt or a summary card. Only the excerpt or card is shown to you, not the full text.
  - Rate the TASK the user asks for, not the document. Document length never raises a rating.
  - Summarizing, explaining, or answering a question from a document: reasoning 0-1 and scope 0-1, unless the user asks for analysis.
  - scope is the size of the deliverable, not the input: a summary or an answer is small; a full rewrite or translation of a long document is large (2).
  - expertise comes from the document's domain as seen in the excerpt (a legal contract, clinical study, or security audit is 1-2; a blog post or general article is 0).
  - Extracting exact values (figures, dates, clauses) into a list or table: precision 1-2.
  - Analysis, critique, risk or compliance review, or comparison across documents: reasoning 1-2 as the task demands.
  - needs_history: a reference to a document attached to THIS request ("this", "the file", "the attached") is NOT a reference to earlier conversation. It is true only if the request depends on earlier turns or on documents shared earlier.

Also report doc_task, the kind of document task:
  summarize (condense the document), qa (answer a question from it), extract (pull specific data out), transform (rewrite, translate, reformat), analyze (review, critique, assess), compare (across documents), other."""

DOC_RESPONSE_SCHEMA = {
    **RESPONSE_SCHEMA,
    "required": RESPONSE_SCHEMA["required"] + ["doc_task"],
    "properties": {**RESPONSE_SCHEMA["properties"], "doc_task": {"type": "string", "enum": list(DOC_TASKS)}},
}

DOC_SCHEMA_INSTRUCTION = (
    "Return exactly one JSON object matching this JSON schema:\n"
    + json.dumps(DOC_RESPONSE_SCHEMA, indent=2)
)

_FENCE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)


def _load_json_object(text: str):
    """Parse a JSON object from model text, tolerating fences or prose around it."""
    cleaned = _FENCE.sub("", text.strip())
    candidates = [cleaned]
    match = _OBJ_RE.search(cleaned)
    if match:
        candidates.append(match.group(0))
    for candidate in candidates:
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except (ValueError, TypeError):
            continue
    return None


def _truthy(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() == "true")


def parse_verdict(text: str) -> dict | None:
    """Parse and validate a classifier reply. Returns the verdict or None.

    Never raises. Any missing / out-of-range dimension → None (caller fails open).
    Booleans default to False if absent or invalid.
    """
    if not text:
        return None
    data = _load_json_object(text)
    if not isinstance(data, dict):
        return None

    ratings = {}
    for d in DIMENSIONS:
        v = data.get(d)
        if isinstance(v, str) and v.strip().lstrip("-").isdigit():  # quoted number: "1"
            v = int(v.strip())
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        v = int(v)
        if v not in (0, 1, 2):
            return None
        ratings[d] = v

    score = sum(ratings.values())
    return {
        "ratings": ratings,
        "score": score,
        "difficulty": "simple" if score <= TIER1_MAX else "moderate" if score <= TIER2_MAX else "complex",
        "needs_history": _truthy(data.get("needs_history")),
        "topic_changed": _truthy(data.get("topic_changed")),
        # Only requested on document turns; missing/invalid → "other" (fail-open).
        "doc_task": data.get("doc_task") if data.get("doc_task") in DOC_TASKS else "other",
    }


def tier_for(verdict: dict, num_tiers: int = 3) -> int:
    """Map a verdict's 0-10 score to a starting tier (1..num_tiers)."""
    s = verdict["score"]
    tier = 1 if s <= TIER1_MAX else 2 if s <= TIER2_MAX else 3
    return min(tier, num_tiers)
