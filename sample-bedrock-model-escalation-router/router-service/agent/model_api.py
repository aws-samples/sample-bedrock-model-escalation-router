"""E16: the standard model API (OpenAI Chat Completions) on the router.

A payload with `messages` and no `prompt` is a model-API request, normally relayed by the
AgentCore Gateway (JWT-verified; its interceptor sets the caller's identity header). This
module only translates at the edges:

  request  → validate, then map `messages` onto the router's inputs: the latest user message,
             the earlier user/assistant turns (history, the same shape run_turn builds from
             Memory), and the application's instructions (`system` / `developer` messages);
  events   → a standard `chat.completion` JSON, or `chat.completion.chunk` SSE with keep-alive
             comments while a lower-tier answer is being checked.

Routing is not here: agent.route_events picks the model exactly as for the hosted UI. The UI's
payload and events are untouched. No prompt or answer text is ever logged.
"""

from __future__ import annotations  # keep type hints importable on Python 3.9 (local tooling)

import json
import queue
import re
import threading
import time
import uuid

from botocore.exceptions import ClientError
from starlette.responses import JSONResponse, StreamingResponse
from strands.types.exceptions import ContextWindowOverflowException, ModelThrottledException

from config import MODEL_TIERS
from model_api_request import (  # noqa: F401  (the request check; re-exported for agent.py)
    MODEL_NAME, ApiError, check_context, context_limit, parse_request)

# Set only by the gateway's interceptor from the verified token (client copies replaced).
USER_ID_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserId"
# E17: the user's email, looked up by the interceptor from the verified identity (label only).
USER_EMAIL_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserEmail"
KEEPALIVE_SECONDS = 10


def is_model_api(payload) -> bool:
    """A model-API request: `messages` without `prompt` (a `prompt` payload is the UI path)."""
    return isinstance(payload, dict) and "messages" in payload and "prompt" not in payload


def header(headers: dict, name: str):
    """Case-insensitive header lookup (HTTP/2 lowercases names)."""
    lower = name.lower()
    for k, v in (headers or {}).items():
        if k.lower() == lower:
            return v
    return None


# --- Response -----------------------------------------------------------------------
def _x_router(meta: dict, done: dict) -> dict:
    """Routing details (extension field): which model answered, how it got there, and cost."""
    tier = meta["final_tier"]
    return {"model": meta["final_model"], "model_id": MODEL_TIERS[tier]["model_id"], "tier": tier,
            "escalation_path": meta["escalation_path"], "difficulty": meta["difficulty"], "score": meta["score"],
            "judge_scores": done["judge_scores"], "cost_usd": done["cost"],
            "cost_if_top_tier_usd": done["cost_if_top_tier"], "latency_seconds": done["latency_seconds"],
            "request_id": meta["request_id"]}


def _usage(record: dict) -> dict:
    """All tokens the router used for the request (classifier, every answer attempt, judge)."""
    i, o = record.get("input_tokens", 0), record.get("output_tokens", 0)
    usage = {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o}
    if record.get("cache_read_tokens"):
        usage["prompt_tokens_details"] = {"cached_tokens": record["cache_read_tokens"]}
    return usage


# --- Errors while answering ------------------------------------------------------------
# Classifier and judge failures never fail a request (fail-open), so a failure here is the answer
# call: an Amazon Bedrock error, raised directly or wrapped by Strands. The error names the model
# and the Bedrock error code, and says what the caller can do.
_BEDROCK_CODE_RE = re.compile(r"An error occurred \((\w+)\)")


def _bedrock_code(err):
    """The Bedrock error code in an exception (or its causes) or an error string, else None."""
    seen = set()
    while isinstance(err, BaseException) and id(err) not in seen:
        seen.add(id(err))
        if isinstance(err, ClientError):
            return err.response.get("Error", {}).get("Code")
        if isinstance(err, ModelThrottledException):
            return "ThrottlingException"
        nxt = err.__cause__ or err.__context__
        if nxt is None:
            m = _BEDROCK_CODE_RE.search(str(err))
            return m.group(1) if m else None
        err = nxt
    m = _BEDROCK_CODE_RE.search(str(err or ""))
    return m.group(1) if m else None


def _overflow(err) -> bool:
    seen = set()
    while isinstance(err, BaseException) and id(err) not in seen:
        if isinstance(err, ContextWindowOverflowException):
            return True
        seen.add(id(err))
        err = err.__cause__ or err.__context__
    return False


def answer_error(err, model: str = None) -> ApiError:
    """A failure while answering (exception or route_events error text) → a specific ApiError."""
    e = _answer_error(err, model)
    e.message = e.message[:1].upper() + e.message[1:]
    return e


def _answer_error(err, model: str = None) -> ApiError:
    code = _bedrock_code(err)
    on = model or "the answer model"
    tag = f" ({code})" if code else (f" ({type(err).__name__})" if isinstance(err, BaseException) else "")
    if _overflow(err):
        return ApiError(400, f"The request is too long for {on}{tag}. Shorten the conversation and retry.",
                        param="messages", code="context_length_exceeded")
    if code in ("ThrottlingException", "throttlingException", "TooManyRequestsException",
                "ServiceQuotaExceededException"):
        return ApiError(429, f"{on} is rate limited by Amazon Bedrock{tag}. Retry after a short wait.",
                        "rate_limit_error", code="rate_limit_exceeded")
    if code in ("ServiceUnavailableException", "ModelNotReadyException"):
        return ApiError(503, f"{on} is temporarily unavailable on Amazon Bedrock{tag}. Retry shortly.",
                        "server_error", code="service_unavailable")
    if code == "ModelTimeoutException":
        return ApiError(504, f"{on} timed out on Amazon Bedrock{tag}. Retry, or shorten the request.",
                        "server_error", code="timeout")
    if code == "ModelErrorException":
        return ApiError(502, f"{on} returned an error on Amazon Bedrock{tag}. Retry.",
                        "server_error", code="model_error")
    if code == "AccessDeniedException":
        return ApiError(500, f"The router cannot use {on}: Amazon Bedrock denied access{tag}. Ask the router "
                             "administrator to check model access and the router's permissions.",
                        "server_error", code="model_access_denied")
    if code == "ValidationException":
        return ApiError(500, f"Amazon Bedrock rejected the router's request to {on}{tag}. Ask the router "
                             "administrator to check the model configuration.", "server_error",
                        code="model_request_invalid")
    return ApiError(500, f"The router failed while answering on {on}{tag}. Retry, or contact the router "
                         "administrator.", "server_error")


def complete(events, record: dict) -> tuple:
    """Non-streaming: run the routing events to the end → (HTTP status, response body)."""
    text, meta, done, failed, calls = [], None, None, None, []
    try:
        for ev in events:   # always to the end: the turn's telemetry record is emitted after `done`
            kind = ev.get("type")
            if kind == "token":
                text.append(ev.get("text", ""))
            elif kind == "tool_calls":   # E18: the model asked the client to run tools
                calls += ev["calls"]
            elif kind == "meta":
                meta = ev
            elif kind == "done":
                done = ev
            elif kind == "error" and failed is None:
                print(f"[model-api] {ev.get('error')}")
                failed = answer_error(ev.get("error"), meta and meta.get("final_model"))
    except Exception as exc:
        print(f"[model-api] routing failed: {exc}")
        e = answer_error(exc, getattr(exc, "router_model", None))
        return e.status, e.body()
    if failed is not None:
        return failed.status, failed.body()
    if meta is None or done is None:
        e = answer_error(None)
        return e.status, e.body()
    message = {"role": "assistant", "content": "".join(text)}
    if calls:   # E18
        message["content"] = message["content"] or None
        message["tool_calls"] = [_tool_call(c) for c in calls]
    return 200, {"id": f"chatcmpl-{meta['request_id']}", "object": "chat.completion", "created": int(time.time()),
                 "model": MODEL_NAME,
                 "choices": [{"index": 0, "message": message, "finish_reason": done.get("finish_reason", "stop")}],
                 "usage": _usage(record), "x_router": _x_router(meta, done)}


def _tool_call(c: dict, index: int = None) -> dict:
    out = {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
    return {"index": index, **out} if index is not None else out


def _sse(obj) -> str:
    return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n"


def stream(events, record: dict, include_usage: bool, ctx):
    """Streaming: SSE body (sync generator; Starlette iterates it in a worker thread).

    The routing events run in their own thread (in the request's context `ctx`, so traces and
    telemetry stay attached to the request). While nothing arrives — a lower-tier answer being
    generated and checked — an SSE comment every KEEPALIVE_SECONDS keeps the connection alive.
    """
    q: queue.Queue = queue.Queue()
    end = object()

    def produce():
        try:
            for ev in events:
                q.put(ev)
        except Exception as e:
            print(f"[model-api] routing failed: {e}")
            q.put({"type": "error", "exception": e})
        finally:
            q.put(end)

    threading.Thread(target=lambda: ctx.run(produce), daemon=True).start()
    cid, created = f"chatcmpl-{uuid.uuid4().hex}", int(time.time())

    def chunk(delta: dict, finish=None, **extra) -> str:
        return _sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": MODEL_NAME,
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}], **extra})

    yield chunk({"role": "assistant", "content": ""})
    meta, n_calls = None, 0
    while True:
        try:
            ev = q.get(timeout=KEEPALIVE_SECONDS)
        except queue.Empty:
            yield ": keep-alive\n\n"
            continue
        if ev is end:
            break
        kind = ev.get("type")
        if kind == "meta":
            meta = ev
        elif kind == "token" and ev.get("text"):
            yield chunk({"content": ev["text"]})
        elif kind == "tool_calls":   # E18: each call whole (name and complete arguments) in one delta
            for c in ev["calls"]:
                yield chunk({"tool_calls": [_tool_call(c, n_calls)]})
                n_calls += 1
        elif kind == "error":
            if ev.get("error"):
                print(f"[model-api] {ev['error']}")
            exc = ev.get("exception")
            err = answer_error(exc, getattr(exc, "router_model", None)) if exc is not None \
                else answer_error(ev.get("error"), meta and meta.get("final_model"))
            yield _sse(err.body())
            break
        elif kind == "done" and meta is not None:
            yield chunk({}, ev.get("finish_reason", "stop"), x_router=_x_router(meta, ev))
            if include_usage:
                yield _sse({"id": cid, "object": "chat.completion.chunk", "created": created, "model": MODEL_NAME,
                            "choices": [], "usage": _usage(record)})
    yield "data: [DONE]\n\n"


def error_response(e: ApiError) -> JSONResponse:
    return JSONResponse(e.body(), status_code=e.status)


def json_response(status: int, body: dict) -> JSONResponse:
    return JSONResponse(body, status_code=status)


def stream_response(body) -> StreamingResponse:
    return StreamingResponse(body, media_type="text/event-stream", headers={"Cache-Control": "no-cache"})
