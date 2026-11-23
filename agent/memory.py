"""AgentCore Memory helper — session-scoped conversation history.

Thin wrapper over the AgentCore Memory data-plane API (boto3 `bedrock-agentcore`:
`create_event` / `list_events`). Its whole job is to keep the conversation with the
user *across turns and across models*: whichever tier answers a turn, it is given the
prior turns from Memory, so context is not lost when routing lands on a different model.

Scoping (isolation is structural, not hand-cleaned):
    actorId   = the user (parent scope)
    sessionId = one conversation (child scope)
A new conversation uses a new sessionId → `get_history` returns an empty list, so a
fresh session never sees another session's turns. We use short-term (session) events
only — long-term / cross-session memory strategies are intentionally NOT enabled, so
conversations never bleed together.

Graceful-when-disabled: if `AGENTCORE_MEMORY_ID` is unset (or any call fails), the
helper degrades to stateless — history is empty and appends are no-ops — so the router
still runs exactly as it did before Memory existed.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import boto3

from config import AWS_REGION, AGENTCORE_MEMORY_ID, HISTORY_MAX_TURNS

_client = boto3.client("bedrock-agentcore", region_name=AWS_REGION)

# Attachment documents (E9) are stored as their own events, tagged with this metadata,
# so they never occupy (or scroll out of) the conversation-turn window.
DOC_KIND = "attachment"
DOC_CHUNK_BYTES = 90_000   # per payload item; the CreateEvent message limit is 100 KB
DOC_MAX_STORED = 20        # most recent distinct documents read back per session
_NOT_DOC = {"eventMetadata": [{"left": {"metadataKey": "kind"}, "operator": "NOT_EXISTS"}]}
_IS_DOC = {"eventMetadata": [{"left": {"metadataKey": "kind"}, "operator": "EQUALS_TO",
                              "right": {"metadataValue": {"stringValue": DOC_KIND}}}]}


# Memory failures are swallowed (the router degrades to stateless); this counter lets the
# per-turn telemetry (E11) report them. Read as a before/after delta around a turn.
error_count = 0


def _count_error() -> None:
    global error_count
    error_count += 1


def enabled() -> bool:
    return bool(AGENTCORE_MEMORY_ID)


def _ts(ev) -> float:
    t = ev.get("eventTimestamp", 0)
    return t.timestamp() if hasattr(t, "timestamp") else float(t or 0)


def get_history(actor_id: str, session_id: str, max_turns: int = None) -> list:
    """Return this session's conversation as [{"role","text"}] oldest → newest.

    Empty on a new/unknown session, when Memory is disabled, or on any error
    (the router then behaves as single-turn for that call).
    """
    return [{"role": t["role"], "text": t["text"]} for t in get_context(actor_id, session_id, max_turns)["turns"]]


def load_turn_context(actor_id: str, session_id: str) -> tuple:
    """E15: (context, documents) for a turn — the conversation/summary and the stored documents,
    read from Memory in parallel (no added latency over the previous sequential reads)."""
    if not enabled() or not session_id:
        return get_context(actor_id, session_id), []
    with ThreadPoolExecutor(max_workers=2) as pool:
        ctx = pool.submit(get_context, actor_id, session_id)
        docs = pool.submit(get_documents, actor_id, session_id)
        return ctx.result(), docs.result()


def get_context(actor_id: str, session_id: str, max_turns: int = None) -> dict:
    """E15: the conversation context for this turn.

    {"turns": [{"role","text","ts"}] oldest → newest, "summary": str | None, "stable": bool}

    With a session summary (compaction), `turns` are the turns after the summary's cutoff —
    a window that only grows between folds, so the prompt's start stays the same (prompt
    caching). `stable` is False when the window had to be cut by recency instead (no summary
    yet past the window, or a fold still pending) — then the start may differ next turn.
    Empty on a new/unknown session, when Memory is disabled, or on any error.
    """
    empty = {"turns": [], "summary": None, "stable": True}
    if not enabled() or not session_id:
        return empty
    max_turns = max_turns or HISTORY_MAX_TURNS

    def turn_events():
        return _client.list_events(
            memoryId=AGENTCORE_MEMORY_ID,
            actorId=actor_id,
            sessionId=session_id,
            includePayloads=True,
            maxResults=max_turns * 2 + 6,  # a turn = user + assistant event; margin to detect overflow
            filter=_NOT_DOC,               # keep document and summary events out of the turn window
        )
    with ThreadPoolExecutor(max_workers=2) as pool:  # summary and turns read in parallel
        fs, fe = pool.submit(get_summary, actor_id, session_id), pool.submit(turn_events)
        summary = fs.result()
        try:
            resp = fe.result()
        except Exception as e:
            _count_error()
            print(f"[memory] list_events failed (continuing stateless): {e}")
            return empty

    events = resp.get("events", [])
    events.sort(key=_ts)  # chronological
    cutoff = summary["cutoff"] if summary else None
    turns = []
    for ev in events:
        if cutoff is not None and _ts(ev) <= cutoff:
            continue  # folded into the summary
        for item in ev.get("payload", []):
            conv = item.get("conversational")
            if not conv:
                continue
            text = (conv.get("content") or {}).get("text", "")
            role = (conv.get("role") or "").lower()
            if text and role in ("user", "assistant"):
                turns.append({"role": role, "text": text, "ts": _ts(ev)})
    stable = len(turns) <= max_turns * 2
    return {"turns": turns[-max_turns * 2:], "summary": summary["text"] if summary else None,
            "stable": stable}


# E15: session summary (compaction) — older turns folded into one running summary event.
SUMMARY_KIND = "summary"
_IS_SUMMARY = {"eventMetadata": [{"left": {"metadataKey": "kind"}, "operator": "EQUALS_TO",
                                  "right": {"metadataValue": {"stringValue": SUMMARY_KIND}}}]}


def get_summary(actor_id: str, session_id: str):
    """The session's latest summary {"text", "cutoff"} or None (none yet, disabled, or error)."""
    if not enabled() or not session_id:
        return None
    try:
        resp = _client.list_events(memoryId=AGENTCORE_MEMORY_ID, actorId=actor_id, sessionId=session_id,
                                   includePayloads=True, filter=_IS_SUMMARY, maxResults=5)
    except Exception as e:
        _count_error()
        print(f"[memory] get_summary failed (continuing without summary): {e}")
        return None
    for ev in sorted(resp.get("events", []), key=_ts, reverse=True):
        for item in ev.get("payload", []):
            content = (item.get("json") or {}).get("content") or {}
            if "summary" in content:
                return {"text": content["summary"], "cutoff": float(content["cutoff"])}
    return None


def save_summary(actor_id: str, session_id: str, text: str, cutoff: float) -> bool:
    """Persist a new running summary covering every turn up to `cutoff` (epoch seconds)."""
    if not enabled() or not session_id:
        return False
    try:
        _client.create_event(
            memoryId=AGENTCORE_MEMORY_ID, actorId=actor_id, sessionId=session_id,
            eventTimestamp=datetime.now(timezone.utc),
            payload=[{"json": {"content": {"summary": text, "cutoff": cutoff}}}],
            metadata={"kind": {"stringValue": SUMMARY_KIND}},
        )
        return True
    except Exception as e:
        _count_error()
        print(f"[memory] save_summary failed (continuing): {e}")
        return False


def append_turn(actor_id: str, session_id: str, role: str, text: str) -> None:
    """Persist one conversational event (role = 'user' or 'assistant'). No-op if disabled."""
    if not enabled() or not session_id or not text:
        return
    try:
        _client.create_event(
            memoryId=AGENTCORE_MEMORY_ID,
            actorId=actor_id,
            sessionId=session_id,
            eventTimestamp=datetime.now(timezone.utc),
            payload=[{"conversational": {"content": {"text": text}, "role": role.upper()}}],
        )
    except Exception as e:
        _count_error()
        print(f"[memory] create_event failed (continuing): {e}")


def _chunks_utf8(text: str, limit: int):
    """Split text into pieces of at most `limit` UTF-8 bytes, never inside a character."""
    data = text.encode("utf-8")
    start = 0
    while start < len(data):
        end = min(start + limit, len(data))
        while end < len(data) and (data[end] & 0xC0) == 0x80:  # continuation byte
            end -= 1
        yield data[start:end].decode("utf-8")
        start = end


def save_document(actor_id: str, session_id: str, doc, card: str) -> None:
    """Persist one attachment as its own event: a header (name, type, card) + text chunks.

    Metadata carries only `kind` and the hex `doc_id` — file names are not allowed by
    the metadata character set and stay inside the payload. No-op if disabled.
    """
    if not enabled() or not session_id:
        return
    header = {"doc_id": doc.doc_id, "name": doc.name, "type": doc.type,
              "pages": doc.pages, "tokens": doc.tokens, "card": card}
    payload = [{"json": {"content": {"header": header}}}]
    payload += [{"json": {"content": {"text": c}}} for c in _chunks_utf8(doc.text, DOC_CHUNK_BYTES)]
    try:
        _client.create_event(
            memoryId=AGENTCORE_MEMORY_ID,
            actorId=actor_id,
            sessionId=session_id,
            eventTimestamp=datetime.now(timezone.utc),
            payload=payload,
            metadata={"kind": {"stringValue": DOC_KIND}, "doc_id": {"stringValue": doc.doc_id}},
        )
    except Exception as e:
        _count_error()
        print(f"[memory] save_document failed (continuing): {e}")


def get_documents(actor_id: str, session_id: str) -> list:
    """Return this session's stored attachments, newest first, de-duplicated by doc_id.

    Each item: {doc_id, name, type, pages, tokens, card, text}. Empty when disabled or
    on any error (the turn then proceeds without prior documents).
    """
    if not enabled() or not session_id:
        return []
    docs, seen, token = [], set(), None
    try:
        while len(docs) < DOC_MAX_STORED:
            kwargs = {"nextToken": token} if token else {}
            resp = _client.list_events(memoryId=AGENTCORE_MEMORY_ID, actorId=actor_id, sessionId=session_id,
                                       includePayloads=True, filter=_IS_DOC, maxResults=DOC_MAX_STORED, **kwargs)
            events = sorted(resp.get("events", []), key=lambda ev: ev.get("eventTimestamp", 0), reverse=True)
            for ev in events:
                header, parts = None, []
                for item in ev.get("payload", []):
                    content = (item.get("json") or {}).get("content") or {}
                    if "header" in content:
                        header = content["header"]
                    elif "text" in content:
                        parts.append(content["text"])
                if not header or header.get("doc_id") in seen:
                    continue
                seen.add(header["doc_id"])
                docs.append({**header, "text": "".join(parts)})
                if len(docs) >= DOC_MAX_STORED:
                    break
            token = resp.get("nextToken")
            if not token:
                break
    except Exception as e:
        _count_error()
        print(f"[memory] get_documents failed (continuing without prior documents): {e}")
        return []
    return docs


def to_messages(history: list, prompt: str, doc_context: str = None, preamble: list = None) -> list:
    """Build a Bedrock Converse `messages` array: prior turns + the current prompt.

    Bedrock requires messages to alternate and begin with a user turn, so leading
    assistant turns are dropped. `doc_context` (attachments, E9) goes into the current
    user message as its own text block ahead of the prompt; None = baseline behavior.

    E15: `preamble` (text blocks: the session documents block, the session summary) opens the
    conversation — the first user message — so it sits at a fixed position that only grows
    when a document is added. The latest message stays last, exactly as typed.
    """
    msgs = []
    for t in history:
        role = "assistant" if t["role"] == "assistant" else "user"
        if t["text"]:
            msgs.append({"role": role, "content": [{"text": t["text"]}]})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    content = [{"text": doc_context}] if doc_context else []
    msgs.append({"role": "user", "content": content + [{"text": prompt}]})
    if preamble:
        msgs[0] = {**msgs[0], "content": [{"text": p} for p in preamble] + msgs[0]["content"]}
    return msgs
