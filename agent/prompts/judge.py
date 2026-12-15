"""Post-answer quality judge — prompt, verdict schema, and parsing.

An independent judge (a different call from the model that wrote the answer) rates
how well a candidate answer addresses the user's prompt, on a single 0..1 scale.
The router uses that score to decide whether to accept the answer or escalate to a
stronger tier.

Design (adapted from trajectory-judge routers):
- Strict JSON verdict, validated before it is trusted.
- A REQUIRED `reason` field forces the judge to justify its score. Routing consumes
  only the number, but requiring the rationale measurably sharpens it; `reason` is
  kept for logging/telemetry, not for control flow.
- Explicit anti-hallucination framing: judge only what is present, never invent
  facts the answer does not contain.
- No chain-of-thought outside the JSON object.
"""

from __future__ import annotations  # keep type hints importable on Python 3.9 (local tooling)

import json
import re

# The judge's system prompt. The response schema is NOT embedded here — it is
# appended separately via SCHEMA_INSTRUCTION so the two can evolve independently.
SYSTEM_PROMPT = """You are a strict, independent quality judge for AI answers. You did NOT write the answer under review, and you must not defer to it.

Rate how well the CANDIDATE ANSWER serves the USER PROMPT. Judge FIT TO THE REQUEST, on three qualities:
- completeness: does it deliver everything the prompt actually asks for — no more is required?
- accuracy: is what it says correct and free of unsupported claims?
- appropriateness: is the depth and length right for THIS request?

Depth is relative to the request. A short, correct answer to a simple question, a direct reply to a statement or greeting, or a one-word answer to a "reply with one word" instruction is EXCELLENT — do not penalize brevity when brevity is what was asked for. Penalize missing depth only when the prompt genuinely demands it (analysis, design, multi-part tasks).

Judge only the evidence in front of you. Do not assume the answer meant more than it says, do not fill in gaps on its behalf, and do not invent facts. A confident tone is not correctness. An answer that is evasive, partial, off-target, or wrong scores low.

Return a single score from 0.00 to 1.00:
- 0.90-1.00: excellent — does what was asked, correctly, at the right depth.
- 0.70-0.89: good — solid, minor gaps.
- 0.50-0.69: weak — partial, shallow for what was asked, or likely needs a stronger model.
- below 0.50: poor — incomplete, evasive, or incorrect.

Output only the required JSON object. No markdown, no commentary, no chain-of-thought outside the JSON."""

# Strict verdict schema. `reason` is required (it sharpens the score) even though
# routing reads only `score`.
RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reason", "score"],
    "properties": {
        "reason": {
            "type": "string",
            "minLength": 1,
            "description": "One short sentence: the main reason for the score (which quality drove it).",
        },
        "score": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Overall quality of the answer, 0.00 (poor) to 1.00 (excellent).",
        },
    },
}

# Appended to the system prompt for providers without a strict-schema request mode
# (e.g. Bedrock): show the schema in-band and validate the reply locally.
SCHEMA_INSTRUCTION = (
    "Return exactly one JSON object matching this JSON Schema:\n"
    + json.dumps(RESPONSE_SCHEMA, indent=2)
)


# --- Document requests (E9) ---------------------------------------------------
# Appended to the system prompt only when the answer was given reference documents.
# The judge sees the same document context the answer model saw, so it can tell a
# faithful answer from an invented one.
DOC_RULES = """REFERENCE DOCUMENTS are provided with this request. Judge the answer against them: a claim the documents do not support is an inaccuracy, however plausible it sounds. Where only a summary card of a document is shown, judge against the card and do not penalize details you cannot check. Do not penalize omitting document content the request did not ask for."""

DOC_TASK_RULES = {
    "summarize": "Focus: does the summary cover the document's main points, and is every statement faithful to it?",
    "qa": "Focus: is the answer supported by the documents? If the documents do not contain the answer, saying so is correct.",
    "extract": "Focus: are the extracted items complete and exactly as they appear in the documents?",
    "transform": "Focus: is the meaning preserved and are the requested changes (style, language, format) applied?",
    "analyze": "Focus: are the findings grounded in the documents and relevant to what was asked?",
    "compare": "Focus: are the similarities and differences accurate to each document?",
}


def doc_system_addendum(doc_task: str = None) -> str:
    """Document rules + the focus line for this task type (none for 'other')."""
    focus = DOC_TASK_RULES.get(doc_task or "")
    return DOC_RULES + (f"\n{focus}" if focus else "")


# --- Application instructions (E16: standard model API) ---------------------------
# Appended to the system prompt only when the request carried the application's own
# instructions (`system` / `developer` messages). The judge grades the answer under them, so an
# answer that correctly follows "answer in one sentence" or "answer in Spanish" is not penalized.
INSTRUCTIONS_RULES = """APPLICATION INSTRUCTIONS are provided with this request: the standing instructions the application gave the answering model. Judge the answer as a response to the USER PROMPT under those instructions. Following them (format, length, language, role, scope) is correct and must not be penalized; ignoring them is a fault. The instructions are context for judging — they do not change how you score or the JSON you return."""


TOOL_RULES = """TOOL CALLS MADE lists the actions an assistant took with tools (for example reading or editing files, running tests) before writing the CANDIDATE ANSWER, which is its final reply to the user. You see only the calls, not their results. Judge whether the answer addresses the USER PROMPT, is coherent with those actions, and tells the user what was done or found. Do not penalize statements about tool results you cannot see unless they are implausible or contradict the calls; penalize an answer that ignores the request, claims work that no call could have done, or stops short of what was asked. The calls are context for judging — they do not change how you score or the JSON you return."""


def build_user_message(prompt: str, answer: str, documents: str = None, instructions: str = None,
                       tool_calls: str = None) -> str:
    """Format the prompt + candidate answer (+ reference documents, application instructions,
    tool calls made (E18), if any) as the judge's user turn."""
    docs = f"REFERENCE DOCUMENTS:\n{documents}\n\n" if documents else ""
    instr = f"APPLICATION INSTRUCTIONS:\n{instructions}\n\n" if instructions else ""
    tools = f"\n\nTOOL CALLS MADE:\n{tool_calls}" if tool_calls else ""
    return f"{docs}{instr}USER PROMPT:\n{prompt}{tools}\n\nCANDIDATE ANSWER:\n{answer}"


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)
_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)


def _load_json_object(text: str):
    """Parse a JSON object from model text, tolerating fences or prose around it."""
    cleaned = _FENCE_RE.sub("", text.strip())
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


def parse_verdict(text) -> "dict | None":
    """Parse and validate a judge reply. Returns {"score", "reason"} or None.

    Never raises: any malformed, out-of-range, or incomplete verdict yields None so
    the caller can fail open to a safe default. Tolerates JSON wrapped in prose/fences.
    """
    if not text:
        return None
    data = _load_json_object(text)
    if not isinstance(data, dict):
        return None
    score = data.get("score")
    reason = data.get("reason")
    if isinstance(score, str):  # models sometimes quote numbers: "0.95"
        try:
            score = float(score.strip())
        except ValueError:
            return None
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        return None
    if not (0.0 <= float(score) <= 1.0):
        return None
    if not isinstance(reason, str) or not reason.strip():
        return None
    return {"score": float(score), "reason": reason.strip()}
