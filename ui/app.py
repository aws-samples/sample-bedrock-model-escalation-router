"""Hosted UI for the AgentCore Model Escalation Router (ECS Fargate behind CloudFront + Cognito).

Sign-in is enforced at CloudFront (Lambda@Edge, aws-samples/cloudfront-authorization-at-edge);
this app re-verifies the Cognito ID token (auth.py) and fails closed. Each turn is sent to the
deployed AgentCore Runtime; the caption shows which tier/model answered and the difficulty score.

New chat = new session_id = isolated, empty history. The session_id is kept in the URL
(?sid=...) so a reconnect or refresh continues the same conversation.
"""

import base64
import json
import os
import uuid

import boto3
import streamlit as st
from botocore.config import Config

import auth

REGION = os.getenv("AWS_REGION", "us-west-2")
RUNTIME_ARN = os.getenv("AGENT_RUNTIME_ARN")
# File types offered in the picker. The agent detects the real type from the bytes and
# enforces all limits (and rejects attachments if the feature is off on the Runtime).
ATTACH_TYPES = ["pdf", "docx", "txt", "md", "csv", "json"]


if not RUNTIME_ARN:
    raise SystemExit("AGENT_RUNTIME_ARN is not set — this UI is deployed by scripts/deploy_ui.sh.")

# Long answers (large documents, escalations) can take minutes before the first token, so wait up
# to AgentCore's synchronous-request limit (15 min). No automatic retry: retrying a timed-out
# turn would run (and bill) the whole turn again.
_rt = boto3.client("bedrock-agentcore", region_name=REGION,
                   config=Config(read_timeout=900, connect_timeout=10, retries={"max_attempts": 1}))


def turn_stream(prompt, session_id, actor_id, files=None, user_email=None):
    """Invoke the deployed AgentCore Runtime and yield its streamed event dicts."""
    body = {"prompt": prompt, "session_id": session_id, "actor_id": actor_id}
    if user_email:  # E17: the verified sign-in email, for the router's Bedrock request labels only
        body["user_email"] = user_email
    if files:  # raw bytes only — extraction happens in the agent
        body["attachments"] = [{"name": f.name, "data_b64": base64.b64encode(f.getvalue()).decode()}
                               for f in files]
    # runtimeSessionId must be >= 33 chars; a uuid4 (36) satisfies it.
    resp = _rt.invoke_agent_runtime(
        agentRuntimeArn=RUNTIME_ARN,
        runtimeSessionId=session_id,
        qualifier="DEFAULT",
        payload=json.dumps(body),
    )
    for raw in resp["response"].iter_lines():
        if not raw:
            continue
        line = raw.decode() if isinstance(raw, bytes) else raw
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                try:
                    yield json.loads(payload)
                except Exception:
                    pass


st.set_page_config(page_title="Model Escalation Router", page_icon="🧭", layout="centered")

# --- identity: verified Cognito user, or nothing renders (fail closed) ---------------
user = auth.current_user(st.context.cookies)
if user is None:
    st.title("🧭 Model Escalation Router")
    st.warning("You are not signed in, or your session has expired.")
    st.markdown("[Sign in](/) · [Sign out](/signout)")
    st.stop()

# --- session: keep session_id in the URL so reconnects continue the conversation ------
def _new_session():
    st.session_state.session_id = str(uuid.uuid4())
    st.session_state.messages = []
    st.query_params["sid"] = st.session_state.session_id

if "session_id" not in st.session_state:
    sid = st.query_params.get("sid", "")
    try:
        st.session_state.session_id = str(uuid.UUID(sid))  # only accept a well-formed id
    except ValueError:
        st.session_state.session_id = str(uuid.uuid4())
    st.query_params["sid"] = st.session_state.session_id
if "messages" not in st.session_state:
    st.session_state.messages = []

with st.sidebar:
    st.header("Session")
    st.caption(f"Signed in as **{user['email'] or user['sub']}**")
    st.markdown("[Sign out](/signout)")
    actor_id = user["sub"]  # opaque, stable per user — used to scope conversation memory
    st.caption(f"session_id:\n`{st.session_state.session_id}`")
    if st.button("🆕 New chat (new session)"):
        _new_session()
        st.rerun()
    st.divider()
    st.caption(f"Runtime: {RUNTIME_ARN.split('/')[-1]}")
    st.caption(f"Region: {REGION}")

st.title("🧭 Model Escalation Router")
st.caption("Watch the tier/model change across turns while context is preserved.")

for m in st.session_state.messages:
    with st.chat_message(m["role"]):
        st.markdown(m["content"])
        if m.get("files"):
            st.caption("📎 " + ", ".join(m["files"]))
        if m.get("meta"):
            st.caption(m["meta"])

submitted = st.chat_input("Ask something, or attach a document and ask about it…",
                          accept_file="multiple", file_type=ATTACH_TYPES)
if submitted:
    prompt, files = (submitted.text or "").strip(), list(submitted.files or [])
    if not prompt:
        st.warning("Add a message with your attachment (for example: “Summarize this document”).")
        st.stop()
    names = [f.name for f in files]
    st.session_state.messages.append({"role": "user", "content": prompt, "files": names})
    with st.chat_message("user"):
        st.markdown(prompt)
        if names:
            st.caption("📎 " + ", ".join(names))

    with st.chat_message("assistant"):
        meta_line = st.empty()
        body = st.empty()
        answer, meta_text = [], ""
        try:
            for event in turn_stream(prompt, st.session_state.session_id, actor_id, files, user["email"]):
                etype = event.get("type")
                if etype == "status":  # progress while a judged answer is prepared
                    meta_line.caption(f"⏳ {event.get('text', '')}")
                elif etype == "meta":
                    path = " → ".join(event.get("escalation_path", []))
                    reclf = " · 🔁 re-classified in context" if event.get("reclassified") else ""
                    r = event.get("ratings") or {}
                    dims = " ".join(f"{k[:4]}={v}" for k, v in r.items())
                    docs_line = ""
                    if event.get("doc_context"):
                        dc = event["doc_context"]
                        docs_line = (f"\n\n_📄 task: {event.get('doc_task')} · full text: "
                                     f"{', '.join(dc.get('full') or []) or '—'} · summary only: "
                                     f"{', '.join(dc.get('cards') or []) or '—'}_")
                    fp = event.get("first_pass")
                    fp_line = ""
                    if fp:
                        fp_dims = " ".join(f"{k[:4]}={v}" for k, v in (fp.get("ratings") or {}).items())
                        fp_line = (f"\n\n_🔁 first pass: score {fp.get('score')}/10 ({fp_dims}) → "
                                   f"in context: {event.get('score')}/10_")
                    meta_text = (f"**{event.get('final_model')}** (tier {event.get('final_tier')}) · "
                                 f"{event.get('difficulty')} (score {event.get('score')}/10) · "
                                 f"path: {path}{reclf}" + (f"\n\n_{dims}_" if dims else "") + fp_line + docs_line)
                    meta_line.caption(meta_text)
                elif etype == "token":
                    answer.append(event.get("text", ""))
                    body.markdown("".join(answer))
                elif etype == "done":
                    meta_text += (f"\n\n_cost ${event.get('cost')} · {event.get('tokens')} tok · "
                                  f"{event.get('latency_seconds')}s · judge {event.get('judge_scores')}_")
                    meta_line.caption(meta_text)
                elif etype == "error":
                    body.error(event.get("error"))
        except Exception as e:
            body.error(f"Run failed: {e}")

    st.session_state.messages.append(
        {"role": "assistant", "content": "".join(answer), "meta": meta_text}
    )
