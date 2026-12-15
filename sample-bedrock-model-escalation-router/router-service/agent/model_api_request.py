"""E16: the model-API request check — validate a Chat Completions request, map it onto the
router's inputs, and enforce the request size limit.

One implementation, run in two places: the router (agent/model_api.py, before any model call)
and the gateway's REQUEST interceptor (bundled into its Lambda by scripts/gateway_setup.py), so a
rejected request gets its standard OpenAI error and status from the interceptor — the AgentCore
Runtime replaces any non-2xx router response with its own 424 RuntimeClientError, so a router
rejection would otherwise reach the client without its message. Standard library, config and
tokens only (the Lambda has no other router dependencies).
"""

from __future__ import annotations  # keep type hints importable on Python 3.9 (local tooling)

import json
import re

from config import MODEL_CATALOG, MODEL_TIERS, MAX_ESCALATION_TIER
from tokens import estimate_tokens

MODEL_NAME = "router"

_TOP_FIELDS = ("model", "messages", "stream", "stream_options", "user", "temperature")
_MESSAGE_FIELDS = ("role", "content", "name")
_INSTRUCTION_ROLES = ("system", "developer")
_TURN_ROLES = ("user", "assistant")
# E18: tool calling (coding agents). Only requests that use these take the tool path.
_TOOL_TOP_FIELDS = ("tools", "tool_choice", "parallel_tool_calls")
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")         # Bedrock toolSpec.name
_TOOL_ID_BAD = re.compile(r"[^a-zA-Z0-9_-]")              # Bedrock toolUseId characters
TIER_MARK = re.compile(r"^rt([1-9])_(.+)$")              # tier marker on tool-call ids the router returns


class ApiError(Exception):
    """A request the router does not serve → an OpenAI-style error object and HTTP status."""

    def __init__(self, status: int, message: str, type_: str = "invalid_request_error",
                 param: str = None, code: str = None):
        super().__init__(message)
        self.status, self.message, self.type, self.param, self.code = status, message, type_, param, code

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "param": self.param, "code": self.code}}


# --- Request ------------------------------------------------------------------------
def _text(content, i: int) -> str:
    """Message content → text. A string, or text content parts; anything else is rejected."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if not (isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)):
                kind = part.get("type") if isinstance(part, dict) else type(part).__name__
                raise ApiError(400, f"messages[{i}]: content part type '{kind}' is not supported; "
                                    "only text content is supported.", param=f"messages[{i}].content",
                               code="unsupported_content")
            parts.append(part["text"])
        return "\n".join(parts)
    raise ApiError(400, f"messages[{i}]: content must be a string or a list of text parts.",
                   param=f"messages[{i}].content")


def parse_request(payload: dict) -> dict:
    """Validate a Chat Completions request and map it onto the router's inputs.

    Returns {"prompt", "history", "instructions", "stream", "include_usage"}:
      - prompt: the last message, which must be from the user;
      - history: the earlier user/assistant messages in order, consecutive messages of one role
        joined (Bedrock requires alternating roles), as [{"role", "text"}];
      - instructions: the `system` / `developer` messages in order, joined; None if absent.
    Raises ApiError for anything the router does not serve (D-E16-3: rejected, never ignored).
    E18: a request with tools (or tool messages) is parsed by parse_tool_request; every other
    request is checked exactly as before.
    """
    if is_tool_request(payload):
        return parse_tool_request(payload)
    extra = [k for k in payload if k not in _TOP_FIELDS]
    if extra:
        raise ApiError(400, f"Unsupported parameter(s): {', '.join(sorted(extra))}. The router supports "
                            f"{', '.join(_TOP_FIELDS)}.", param=sorted(extra)[0], code="unsupported_parameter")
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise ApiError(400, f"Missing 'model'. Use model \"{MODEL_NAME}\".", param="model")
    if model != MODEL_NAME:
        raise ApiError(404, f"The model '{model}' does not exist on this endpoint. Use model \"{MODEL_NAME}\".",
                       param="model", code="model_not_found")
    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise ApiError(400, "'stream' must be a boolean.", param="stream")
    include_usage = False
    opts = payload.get("stream_options")
    if opts is not None:
        if not stream:
            raise ApiError(400, "'stream_options' is only allowed when 'stream' is true.", param="stream_options")
        if not isinstance(opts, dict) or any(k != "include_usage" for k in opts) \
                or not isinstance(opts.get("include_usage", False), bool):
            raise ApiError(400, "'stream_options' supports only 'include_usage' (boolean).", param="stream_options")
        include_usage = opts.get("include_usage", False)
    if payload.get("user") is not None and not isinstance(payload["user"], str):
        raise ApiError(400, "'user' must be a string.", param="user")

    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ApiError(400, "'messages' must be a non-empty list.", param="messages")
    instructions, turns = [], []
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            raise ApiError(400, f"messages[{i}] must be an object.", param=f"messages[{i}]")
        extra = [k for k in m if k not in _MESSAGE_FIELDS]
        if extra:
            raise ApiError(400, f"messages[{i}]: unsupported field(s): {', '.join(sorted(extra))}.",
                           param=f"messages[{i}].{sorted(extra)[0]}", code="unsupported_parameter")
        role = m.get("role")
        if role not in _INSTRUCTION_ROLES + _TURN_ROLES:
            raise ApiError(400, f"messages[{i}]: role '{role}' is not supported; use system, developer, user, "
                                "or assistant.", param=f"messages[{i}].role")
        text = _text(m.get("content"), i)
        if role in _INSTRUCTION_ROLES:
            if text.strip():
                instructions.append(text)
        elif turns and turns[-1]["role"] == role:
            turns[-1]["text"] += "\n\n" + text
        else:
            turns.append({"role": role, "text": text})
    if not turns or turns[-1]["role"] != "user" or not turns[-1]["text"].strip():
        raise ApiError(400, "The last message must be a non-empty message with role 'user'.", param="messages")
    return {"prompt": turns[-1]["text"], "history": turns[:-1],
            "instructions": "\n\n".join(instructions) or None,
            "stream": stream, "include_usage": include_usage, **_temperature(payload)}


def _temperature(payload: dict) -> dict:
    """`temperature` for the answering model: {} when absent, else {"temperature": t}. Bedrock Converse
    accepts 0-1 (OpenAI allows up to 2), so a larger value is rejected rather than changed. The router's
    own classifier and judge keep their fixed setting — routing does not depend on it."""
    if payload.get("temperature") is None:
        return {}
    t = payload["temperature"]
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 <= t <= 1:
        raise ApiError(400, "'temperature' must be a number from 0 to 1 on this endpoint.", param="temperature")
    return {"temperature": float(t)}


def is_tool_request(payload) -> bool:
    """E18: the request uses tools — `tools`, or earlier tool calls / results in the conversation."""
    if not isinstance(payload, dict):
        return False
    if "tools" in payload:
        return True
    msgs = payload.get("messages")
    return isinstance(msgs, list) and any(isinstance(m, dict) and (m.get("role") == "tool" or "tool_calls" in m)
                                          for m in msgs)


def _common(payload: dict) -> tuple:
    """model / stream / stream_options / user, checked as in parse_request → (stream, include_usage)."""
    model = payload.get("model")
    if not isinstance(model, str) or not model:
        raise ApiError(400, f"Missing 'model'. Use model \"{MODEL_NAME}\".", param="model")
    if model != MODEL_NAME:
        raise ApiError(404, f"The model '{model}' does not exist on this endpoint. Use model \"{MODEL_NAME}\".",
                       param="model", code="model_not_found")
    stream = payload.get("stream", False)
    if not isinstance(stream, bool):
        raise ApiError(400, "'stream' must be a boolean.", param="stream")
    include_usage = False
    opts = payload.get("stream_options")
    if opts is not None:
        if not stream:
            raise ApiError(400, "'stream_options' is only allowed when 'stream' is true.", param="stream_options")
        if not isinstance(opts, dict) or any(k != "include_usage" for k in opts) \
                or not isinstance(opts.get("include_usage", False), bool):
            raise ApiError(400, "'stream_options' supports only 'include_usage' (boolean).", param="stream_options")
        include_usage = opts.get("include_usage", False)
    if payload.get("user") is not None and not isinstance(payload["user"], str):
        raise ApiError(400, "'user' must be a string.", param="user")
    return stream, include_usage


def _tool_id(raw, param: str) -> tuple:
    """A client tool-call id → (Bedrock toolUseId, tier marked by the router or None)."""
    if not isinstance(raw, str) or not raw:
        raise ApiError(400, f"{param}: a tool call id (string) is required.", param=param)
    m = TIER_MARK.match(raw)
    tier, base = (int(m.group(1)), m.group(2)) if m else (None, raw)
    return _TOOL_ID_BAD.sub("_", base)[:64], tier


def _tools(payload: dict) -> list:
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        raise ApiError(400, "'tools' must be a non-empty list (the conversation contains tool calls).", param="tools")
    specs, names = [], set()
    for i, t in enumerate(tools):
        fn = t.get("function") if isinstance(t, dict) else None
        if not isinstance(t, dict) or t.get("type") != "function" or not isinstance(fn, dict) \
                or any(k not in ("type", "function") for k in t):
            raise ApiError(400, f"tools[{i}]: only {{\"type\": \"function\", \"function\": {{...}}}} tools are "
                                "supported.", param=f"tools[{i}]", code="unsupported_tool")
        extra = [k for k in fn if k not in ("name", "description", "parameters", "strict")]
        if extra:
            raise ApiError(400, f"tools[{i}].function: unsupported field(s): {', '.join(sorted(extra))}.",
                           param=f"tools[{i}].function.{sorted(extra)[0]}", code="unsupported_parameter")
        name = fn.get("name")
        if not isinstance(name, str) or not _TOOL_NAME.match(name) or name in names:
            raise ApiError(400, f"tools[{i}].function.name must be unique and match [a-zA-Z0-9_-]{{1,64}}.",
                           param=f"tools[{i}].function.name")
        names.add(name)
        params = fn.get("parameters", {"type": "object", "properties": {}})
        if not isinstance(params, dict):
            raise ApiError(400, f"tools[{i}].function.parameters must be a JSON Schema object.",
                           param=f"tools[{i}].function.parameters")
        spec = {"name": name, "inputSchema": {"json": params}}
        if isinstance(fn.get("description"), str) and fn["description"]:
            spec["description"] = fn["description"]
        specs.append({"toolSpec": spec})
    return specs


def _tool_choice(payload: dict, names: set):
    """→ Converse toolChoice, None for auto (the default), or "none"."""
    choice = payload.get("tool_choice")
    if choice is None or choice == "auto":
        return None
    if choice == "required":
        return {"any": {}}
    if choice == "none":
        return "none"
    if isinstance(choice, dict) and choice.get("type") == "function" and isinstance(choice.get("function"), dict) \
            and choice["function"].get("name") in names:
        return {"tool": {"name": choice["function"]["name"]}}
    raise ApiError(400, "'tool_choice' must be \"auto\", \"required\", \"none\", or a function in 'tools'.",
                   param="tool_choice")


def parse_tool_request(payload: dict) -> dict:
    """E18: a Chat Completions request with tools → the router's inputs for per-task routing.

    Returns the keys of parse_request (prompt = the user's latest written request, history = the
    earlier written turns, instructions, stream, include_usage) plus:
      tools / tool_choice — Converse toolConfig parts;
      conversation — the whole conversation as Converse messages (tool calls as toolUse blocks,
        results as toolResult blocks, consecutive same-role messages merged);
      task_start — True when the last message is the user's (a new task), False when it is a tool
        result (the task continues);
      tier_marker — the tier the router marked on its latest tool calls (None when absent).
    """
    extra = [k for k in payload if k not in _TOP_FIELDS + _TOOL_TOP_FIELDS]
    if extra:
        raise ApiError(400, f"Unsupported parameter(s): {', '.join(sorted(extra))}. The router supports "
                            f"{', '.join(_TOP_FIELDS + _TOOL_TOP_FIELDS)}.", param=sorted(extra)[0],
                       code="unsupported_parameter")
    stream, include_usage = _common(payload)
    if payload.get("parallel_tool_calls", True) is not True:
        raise ApiError(400, "'parallel_tool_calls': false is not supported (the model may return several tool "
                            "calls in one reply).", param="parallel_tool_calls", code="unsupported_parameter")
    tools = _tools(payload)
    choice = _tool_choice(payload, {t["toolSpec"]["name"] for t in tools})
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ApiError(400, "'messages' must be a non-empty list.", param="messages")

    instructions, conversation, written, marker, last_role = [], [], [], None, None
    known_ids = set()

    def add(role, blocks):
        if conversation and conversation[-1]["role"] == role:
            conversation[-1]["content"] += blocks
        else:
            conversation.append({"role": role, "content": list(blocks)})

    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            raise ApiError(400, f"messages[{i}] must be an object.", param=f"messages[{i}]")
        role = m.get("role")
        allowed = {"assistant": ("tool_calls",), "tool": ("tool_call_id",)}.get(role, ())
        extra = [k for k in m if k not in _MESSAGE_FIELDS + allowed]
        if extra:
            raise ApiError(400, f"messages[{i}]: unsupported field(s): {', '.join(sorted(extra))}.",
                           param=f"messages[{i}].{sorted(extra)[0]}", code="unsupported_parameter")
        if role in _INSTRUCTION_ROLES:
            text = _text(m.get("content"), i)
            if text.strip():
                instructions.append(text)
            continue
        if role == "user":
            text = _text(m.get("content"), i)
            add("user", [{"text": text}] if text else [])
            written.append({"role": "user", "text": text})
        elif role == "assistant":
            content = m.get("content")
            text = "" if content is None else _text(content, i)
            blocks = [{"text": text}] if text.strip() else []
            calls = m.get("tool_calls") or []
            if not isinstance(calls, list):
                raise ApiError(400, f"messages[{i}].tool_calls must be a list.", param=f"messages[{i}].tool_calls")
            mark = None
            for j, c in enumerate(calls):
                p = f"messages[{i}].tool_calls[{j}]"
                fn = c.get("function") if isinstance(c, dict) else None
                if not isinstance(fn, dict) or c.get("type", "function") != "function":
                    raise ApiError(400, f"{p}: a function tool call is required.", param=p)
                uid, t = _tool_id(c.get("id"), f"{p}.id")
                mark = mark or t
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (TypeError, ValueError):
                    raise ApiError(400, f"{p}.function.arguments must be a JSON object string.",
                                   param=f"{p}.function.arguments")
                if not isinstance(args, dict):
                    raise ApiError(400, f"{p}.function.arguments must be a JSON object.", param=f"{p}.function.arguments")
                known_ids.add(uid)
                blocks.append({"toolUse": {"toolUseId": uid, "name": fn.get("name"), "input": args}})
            if calls:
                marker = mark
            if not blocks:
                raise ApiError(400, f"messages[{i}]: an assistant message needs content or tool_calls.",
                               param=f"messages[{i}]")
            add("assistant", blocks)
            if text.strip() or calls:   # a tool-only reply still separates the user's requests
                used = ", ".join(dict.fromkeys(b["toolUse"]["name"] for b in blocks if "toolUse" in b))
                written.append({"role": "assistant", "text": text if text.strip() else f"[used tools: {used}]"})
        elif role == "tool":
            uid, _ = _tool_id(m.get("tool_call_id"), f"messages[{i}].tool_call_id")
            if uid not in known_ids:
                raise ApiError(400, f"messages[{i}].tool_call_id does not match an earlier tool call.",
                               param=f"messages[{i}].tool_call_id")
            text = _text(m.get("content"), i)
            add("user", [{"toolResult": {"toolUseId": uid, "content": [{"text": text or "(empty)"}]}}])
        else:
            raise ApiError(400, f"messages[{i}]: role '{role}' is not supported; use system, developer, user, "
                                "assistant, or tool.", param=f"messages[{i}].role")
        last_role = role

    if not conversation or conversation[0]["role"] != "user":
        raise ApiError(400, "The conversation must start with a user message.", param="messages")
    if last_role not in ("user", "tool"):
        raise ApiError(400, "The last message must be from the user or a tool result.", param="messages")
    for msg in conversation:   # a user message made only of an empty text part
        msg["content"] = [b for b in msg["content"] if not ("text" in b and not b["text"])] or [{"text": " "}]
    merged = []
    for t in written:   # earlier written turns, consecutive same-role joined (as parse_request)
        if merged and merged[-1]["role"] == t["role"]:
            merged[-1]["text"] += "\n\n" + t["text"]
        else:
            merged.append(dict(t))
    last_user = max((k for k, t in enumerate(merged) if t["role"] == "user"), default=None)
    if last_user is None or not merged[last_user]["text"].strip():
        raise ApiError(400, "The conversation needs a non-empty user request.", param="messages")
    if choice == "none" and any("toolUse" in b for msg in conversation for b in msg["content"]):
        raise ApiError(400, "'tool_choice': \"none\" is not supported once the conversation has tool calls.",
                       param="tool_choice", code="unsupported_parameter")
    return {"prompt": merged[last_user]["text"], "history": merged[:last_user],
            "instructions": "\n\n".join(instructions) or None, "stream": stream, "include_usage": include_usage,
            **_temperature(payload),
            "tools": tools, "tool_choice": choice, "conversation": conversation,
            "task_start": last_role == "user", "tier_marker": marker}


def context_limit() -> int:
    """D-E16-4: the largest request (tokens) the router accepts. Input and answer share a model's
    context window, and the answer call sets no output cap (each model's own maximum applies), so
    each tier model routing can use (tiers 1..MAX_ESCALATION_TIER) accepts its window minus its
    longest answer; the limit is the smallest of those."""
    ceiling = min(MAX_ESCALATION_TIER, len(MODEL_TIERS))
    models = [MODEL_CATALOG[MODEL_TIERS[t]["model_id"]] for t in range(1, ceiling + 1)]
    return min(m["context_window"] - m["max_output"] for m in models)


def check_context(req: dict) -> None:
    """Reject a request larger than context_limit() with the standard error (estimated tokens,
    the same conservative estimate used for documents)."""
    text = (req["instructions"] or "") + req["prompt"] + "".join(t["text"] for t in req["history"])
    if req.get("tools"):   # E18: the tool definitions and the whole conversation (calls and results)
        text = (req["instructions"] or "") + json.dumps(req["tools"]) + json.dumps(req["conversation"])
    tokens, limit = estimate_tokens(text), context_limit()
    if tokens > limit:
        raise ApiError(400, f"This request is about {tokens} tokens; the router accepts at most {limit} tokens "
                            "per request (messages and instructions). Shorten the conversation and retry.",
                       param="messages", code="context_length_exceeded")
