"""E17: per-request labels on every Bedrock call (Converse / ConverseStream `requestMetadata`).

Bedrock sees every call from the router's own execution role. These labels say who and what each
call is for — user, session, request, client, step, answering model, attempt — so Bedrock model
invocation logs can be filtered by user and joined to the router's per-turn record (`requestId`).

A label, never an input: `requestMetadata` is not part of the prompt (the model never sees it), so
prompts, routing, the judge, and caching are unchanged. Values are cleaned to Bedrock's allowed
characters and length, so a label can never make a call fail. REQUEST_METADATA=off sends exactly
the requests the router sent before E17.
"""

from __future__ import annotations  # keep type hints importable on Python 3.9 (local tooling)

import os
import re

ENABLED = os.getenv("REQUEST_METADATA", "on").strip().lower() != "off"
MODEL_NAME = "router"
MAX_LEN = 256   # Bedrock: key and value at most 256 characters; at most 16 entries (we send ≤ 9)
# Bedrock's value pattern is [a-zA-Z0-9\s:_@$#=/+,-.]; whitespace is narrowed to a plain space.
_NOT_ALLOWED = re.compile(r"[^a-zA-Z0-9 :_@$#=/+,\-.]")


def clean(value) -> str:
    return _NOT_ALLOWED.sub("_", str(value))[:MAX_LEN]


class Labels:
    """The labels of one request. Created per turn by the caller that knows the user; the routing
    pipeline adds the request id; each Bedrock call adds its own step, model, and attempt."""

    def __init__(self, user_sub: str = None, user_email: str = None, session_id: str = None,
                 client: str = "hosted-ui"):
        email = (user_email or "").strip()
        self.base = {"userId": email or user_sub, "userSub": user_sub, "sessionId": session_id,
                     "client": client, "requestedModel": MODEL_NAME}

    def set_request(self, request_id: str) -> None:
        self.base["requestId"] = request_id

    def for_call(self, step: str, model: str = None, attempt: int = None):
        """`requestMetadata` for one call, or None when labels are switched off."""
        if not ENABLED:
            return None
        labels = {**self.base, "step": step, "routeTier": model, "attempt": attempt}
        out = {}
        for k, v in labels.items():
            if v is None:
                continue
            v = clean(v)
            if v:
                out[k] = v
        return out


def metadata(labels, step: str, model: str = None, attempt: int = None):
    """`requestMetadata` for a call made with these labels; None without labels."""
    return labels.for_call(step, model, attempt) if labels is not None else None
