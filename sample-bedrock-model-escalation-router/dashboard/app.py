"""Streamlit dashboard for the AI Governance Platform."""

import json
import os
import time

import boto3
import pandas as pd
import requests
import streamlit as st
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

st.set_page_config(page_title="AI Governance Platform", layout="wide")

# ---------- Apple-inspired styling ----------
st.markdown(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&display=swap');

    html, body, [class*="css"], .stApp, [data-testid="stAppViewContainer"] {
        font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'SF Pro Display',
                     'Helvetica Neue', sans-serif;
        -webkit-font-smoothing: antialiased;
    }

    .stApp { background-color: #fbfbfd; }

    /* Constrain content width and add generous breathing room */
    .block-container {
        max-width: 1080px;
        padding-top: 2.5rem;
        padding-bottom: 4rem;
    }

    /* Typography — large, light, tight tracking (Apple hallmark) */
    h1 { font-weight: 600 !important; letter-spacing: -0.03em !important; font-size: 3rem !important; line-height: 1.05 !important; color: #1d1d1f !important; }
    h2 { font-weight: 600 !important; letter-spacing: -0.02em !important; color: #1d1d1f !important; }
    h3 { font-weight: 500 !important; letter-spacing: -0.01em !important; color: #1d1d1f !important; }
    .stMarkdown p, .stMarkdown li { color: #424245; font-weight: 400; line-height: 1.6; }

    /* Primary buttons — the Apple blue pill */
    .stButton > button {
        border-radius: 980px;
        border: none;
        padding: 0.6rem 1.6rem;
        font-weight: 500;
        font-size: 0.95rem;
        transition: all 0.2s ease;
    }
    .stButton > button[kind="primary"] { background-color: #0071e3; color: #ffffff; }
    .stButton > button[kind="primary"]:hover { background-color: #0077ed; transform: scale(1.02); box-shadow: 0 4px 14px rgba(0,113,227,0.3); }
    .stButton > button[kind="secondary"] { background-color: #ffffff; color: #0071e3; border: 1px solid #d2d2d7; }
    .stButton > button[kind="secondary"]:hover { border-color: #0071e3; }

    /* Metrics — clean cards with hairline borders */
    [data-testid="stMetric"] {
        background-color: #ffffff;
        border: 1px solid #e8e8ed;
        border-radius: 18px;
        padding: 1.2rem 1.4rem;
        box-shadow: 0 1px 3px rgba(0,0,0,0.04);
    }
    [data-testid="stMetricLabel"] { color: #6e6e73; font-weight: 500; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.03em; }
    [data-testid="stMetricLabel"] p { color: #6e6e73 !important; }
    [data-testid="stMetricValue"] { font-weight: 600; letter-spacing: -0.02em; color: #1d1d1f; }

    /* Inputs — rounded, hairline borders. Let widget text keep its own (dark) color. */
    .stTextArea textarea, .stTextInput input, .stNumberInput input {
        border-radius: 14px !important;
        border: 1px solid #d2d2d7 !important;
        background-color: #ffffff !important;
        color: #1d1d1f !important;
    }
    /* BaseWeb input containers render the grey box — force white everywhere */
    [data-baseweb="input"], [data-baseweb="base-input"], [data-baseweb="textarea"] {
        background-color: #ffffff !important;
        border-radius: 14px !important;
    }
    /* Number-input: the whole widget + its inner containers */
    [data-testid="stNumberInput"] div {
        background-color: #ffffff !important;
    }
    [data-testid="stNumberInput"] > div {
        border-radius: 14px !important;
        border: 1px solid #d2d2d7 !important;
        overflow: hidden;
    }
    [data-testid="stNumberInput"] button {
        background-color: #ffffff !important;
        color: #1d1d1f !important;
        border: none !important;
    }
    [data-testid="stNumberInput"] button:hover { background-color: #f5f5f7 !important; }
    .stTextArea textarea:focus, .stTextInput input:focus, .stNumberInput input:focus {
        border-color: #0071e3 !important;
        box-shadow: 0 0 0 3px rgba(0,113,227,0.15) !important;
    }
    /* Select / dropdown — rounded, readable text */
    [data-baseweb="select"] > div {
        border-radius: 14px !important;
        border-color: #d2d2d7 !important;
        background-color: #ffffff !important;
    }
    [data-baseweb="select"] div { color: #1d1d1f !important; }
    /* Dropdown popover options — white bg, dark text (fixes invisible text) */
    [data-baseweb="popover"] li { color: #1d1d1f !important; background-color: #ffffff !important; }
    [data-baseweb="popover"] li:hover { background-color: #f5f5f7 !important; }

    /* Sliders — Apple blue */
    [data-testid="stSlider"] [role="slider"] { background-color: #0071e3 !important; }

    /* Code blocks — soft, not harsh black */
    .stCode, code { border-radius: 12px !important; font-family: 'SF Mono', 'Menlo', monospace !important; }

    /* Expanders — subtle card */
    [data-testid="stExpander"] { border: 1px solid #e8e8ed; border-radius: 16px; background-color: #ffffff; }

    /* Alerts (success/info/warning) — rounded */
    [data-testid="stAlert"] { border-radius: 14px; }

    /* Dataframes — rounded */
    [data-testid="stDataFrame"] { border-radius: 14px; overflow: hidden; }

    /* Widget labels (slider / selectbox / input captions) — must be visible & dark */
    [data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] p,
    .stSelectbox label, .stSlider label, .stNumberInput label, .stTextInput label, .stTextArea label {
        color: #1d1d1f !important;
        font-weight: 500 !important;
        font-size: 0.9rem !important;
    }
    /* Selected value shown in a closed selectbox */
    [data-baseweb="select"] span { color: #1d1d1f !important; }
    /* Slider min/max/current value readouts */
    [data-testid="stSlider"] div, [data-testid="stSliderTickBarMin"],
    [data-testid="stSliderTickBarMax"], [data-testid="stThumbValue"] { color: #1d1d1f !important; }

    /* ---- Top segmented nav (built from st.radio) ---- */
    div[role="radiogroup"] {
        display: flex;
        gap: 4px;
        background: #f0f0f3;
        border-radius: 16px;
        padding: 6px;
        width: fit-content;
        margin: 0 auto 0.5rem auto;
    }
    /* Each option becomes a pill; hide the actual radio circle */
    div[role="radiogroup"] label {
        margin: 0 !important;
        padding: 0.5rem 1.4rem !important;
        border-radius: 12px !important;
        cursor: pointer;
        transition: all 0.2s ease;
        background: transparent;
    }
    div[role="radiogroup"] label:hover { background: #e8e8ed; }
    div[role="radiogroup"] label > div:first-child { display: none !important; }  /* hide radio dot */
    div[role="radiogroup"] label p {
        color: #6e6e73 !important;
        font-weight: 500 !important;
        font-size: 0.95rem !important;
        margin: 0 !important;
    }
    /* Selected pill — white with shadow (the sliding indicator look) */
    div[role="radiogroup"] label:has(input:checked) {
        background: #ffffff !important;
        box-shadow: 0 1px 4px rgba(0,0,0,0.1);
    }
    div[role="radiogroup"] label:has(input:checked) p {
        color: #1d1d1f !important;
        font-weight: 600 !important;
    }

    /* Hide Streamlit chrome for a cleaner canvas */
    #MainMenu { visibility: hidden; }
    footer { visibility: hidden; }
    [data-testid="stHeader"] { background: transparent; }

    /* Reusable card container */
    .surface {
        background: #ffffff;
        border: 1px solid #e8e8ed;
        border-radius: 20px;
        padding: 1.5rem 1.75rem;
        box-shadow: 0 1px 3px rgba(0,0,0,0.04);
        margin-bottom: 1rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

ROUTER_URL = os.getenv("ROUTER_FUNCTION_URL", "")
WORKFLOW_URL = os.getenv("WORKFLOW_FUNCTION_URL", "")
AWS_REGION = os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1"))
REQUESTS_TABLE = os.getenv("REQUESTS_TABLE", "EscalationRouterRequests")
WORKFLOWS_TABLE = os.getenv("WORKFLOWS_TABLE", "EscalationRouterWorkflows")
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.getenv("COGNITO_CLIENT_ID", "")


# ============================================================
# AUTHENTICATION (Amazon Cognito)
# ============================================================
def _cognito_login(username: str, password: str) -> dict:
    """Authenticate against Cognito via USER_PASSWORD_AUTH. Returns role info or raises."""
    client = boto3.client("cognito-idp", region_name=AWS_REGION)
    resp = client.initiate_auth(
        ClientId=COGNITO_CLIENT_ID,
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": username, "PASSWORD": password},
    )
    access_token = resp["AuthenticationResult"]["AccessToken"]
    # Fetch the user's group membership to determine role (admin vs viewer).
    groups_resp = client.admin_list_groups_for_user(
        Username=username, UserPoolId=COGNITO_USER_POOL_ID
    ) if COGNITO_USER_POOL_ID else {"Groups": []}
    group_names = [g["GroupName"] for g in groups_resp.get("Groups", [])]
    role = "admin" if "admins" in group_names else "viewer"
    return {"username": username, "role": role, "access_token": access_token}


def _render_login():
    """Render the styled login screen and stop the app until authenticated."""
    st.markdown("<div style='max-width:380px; margin:4rem auto 0 auto;'>", unsafe_allow_html=True)
    st.markdown(
        "<h1 style='font-size:2rem; text-align:center;'>AI Governance Platform</h1>"
        "<p style='text-align:center; color:#6e6e73; margin-top:-0.5rem;'>Sign in to continue</p>",
        unsafe_allow_html=True,
    )
    with st.form("login_form"):
        username = st.text_input("Username")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in", type="primary", use_container_width=True)
    if submitted:
        if not COGNITO_CLIENT_ID:
            st.error("Auth is not configured (COGNITO_CLIENT_ID missing). Deploy via CDK to enable login.")
        else:
            try:
                st.session_state["auth"] = _cognito_login(username, password)
                st.rerun()
            except Exception as e:
                name = type(e).__name__
                if "NotAuthorized" in name or "UserNotFound" in name:
                    st.error("Incorrect username or password.")
                elif "PasswordResetRequired" in name or "NewPasswordRequired" in name or "Challenge" in str(e):
                    st.error("This account needs a permanent password set. Do it in the Cognito console, then sign in.")
                else:
                    st.error(f"Login failed: {e}")
    st.markdown("</div>", unsafe_allow_html=True)
    st.stop()


# Gate the app: if auth is configured and the user isn't logged in, show login.
if COGNITO_CLIENT_ID and "auth" not in st.session_state:
    _render_login()

# Resolve the current user's role (defaults to admin when auth is disabled, e.g. local dev).
AUTH = st.session_state.get("auth", {"username": "local-dev", "role": "admin"})
USER_ROLE = AUTH["role"]
IS_ADMIN = USER_ROLE == "admin"


def _signed_post(url: str, payload: dict, timeout: int) -> dict:
    body = json.dumps(payload)
    # Local dev server (Flask) isn't Lambda — skip SigV4 signing for localhost.
    if "localhost" in url or "127.0.0.1" in url:
        resp = requests.post(url, data=body, headers={"Content-Type": "application/json"}, timeout=timeout)
        resp.raise_for_status()
        return resp.json()
    session = boto3.Session()
    credentials = session.get_credentials()
    aws_request = AWSRequest(
        method="POST",
        url=url,
        data=body,
        headers={"Content-Type": "application/json"},
    )
    SigV4Auth(credentials, "lambda", AWS_REGION).add_auth(aws_request)
    prepared_headers = dict(aws_request.headers.items())
    resp = requests.post(url, data=body, headers=prepared_headers, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


# Curated model catalog — must stay in sync with lambda/router/config.py MODEL_CATALOG.
# Ordered cheapest → most capable. Prices are USD per 1K tokens (input / output).
MODEL_CATALOG = {
    "us.amazon.nova-micro-v1:0": {"label": "Nova Micro", "in": 0.000035, "out": 0.00014},
    "us.amazon.nova-lite-v1:0": {"label": "Nova Lite", "in": 0.00006, "out": 0.00024},
    "us.amazon.nova-pro-v1:0": {"label": "Nova Pro", "in": 0.0008, "out": 0.0032},
    "us.anthropic.claude-haiku-4-5-20251001-v1:0": {"label": "Claude Haiku 4.5", "in": 0.001, "out": 0.005},
    "us.meta.llama3-3-70b-instruct-v1:0": {"label": "Llama 3.3 70B", "in": 0.00072, "out": 0.00072},
    "us.meta.llama4-maverick-17b-instruct-v1:0": {"label": "Llama 4 Maverick", "in": 0.00024, "out": 0.00097},
    "us.mistral.pixtral-large-2502-v1:0": {"label": "Mistral Pixtral Large", "in": 0.002, "out": 0.006},
    "us.anthropic.claude-sonnet-4-6": {"label": "Claude Sonnet 4.6", "in": 0.003, "out": 0.015},
    "us.anthropic.claude-opus-4-8": {"label": "Claude Opus 4.8", "in": 0.005, "out": 0.025},
}

DEFAULT_TIER_MODELS = {
    1: "us.amazon.nova-pro-v1:0",
    2: "us.anthropic.claude-sonnet-4-6",
    3: "us.anthropic.claude-opus-4-8",
}


def model_label(model_id: str) -> str:
    """Dropdown label with pricing, e.g. 'Nova Pro — $0.80 / $3.20 per 1M tok'."""
    m = MODEL_CATALOG[model_id]
    return f"{m['label']} — ${m['in'] * 1000:.2f} / ${m['out'] * 1000:.2f} per 1M tok"


def budget_dial(value: float, max_value: float = 5.0, accent: str = "#0071e3") -> None:
    """Render a circular gauge showing the selected budget as a filled arc."""
    pct = max(0.0, min(1.0, value / max_value))
    radius = 74
    circumference = 2 * 3.14159 * radius
    dash = circumference * pct
    gap = circumference - dash
    st.markdown(
        f"""
        <div style="display:flex; justify-content:center; margin:0.25rem 0 0.75rem 0;">
          <svg width="180" height="180" viewBox="0 0 180 180">
            <circle cx="90" cy="90" r="{radius}" fill="none" stroke="#e8e8ed" stroke-width="14"/>
            <circle cx="90" cy="90" r="{radius}" fill="none" stroke="{accent}" stroke-width="14"
                    stroke-linecap="round" stroke-dasharray="{dash} {gap}"
                    transform="rotate(-90 90 90)"/>
            <text x="90" y="84" text-anchor="middle" font-family="Inter, sans-serif"
                  font-size="30" font-weight="600" fill="#1d1d1f">${value:.2f}</text>
            <text x="90" y="108" text-anchor="middle" font-family="Inter, sans-serif"
                  font-size="12" font-weight="500" fill="#86868b"
                  letter-spacing="0.05em">PER REQUEST</text>
          </svg>
        </div>
        """,
        unsafe_allow_html=True,
    )


def tier_model_selector(tier: int, key_prefix: str) -> str:
    """Render a model dropdown for one tier, return the chosen model_id."""
    ids = list(MODEL_CATALOG.keys())
    default_id = DEFAULT_TIER_MODELS[tier]
    return st.selectbox(
        f"Tier {tier} model",
        ids,
        index=ids.index(default_id),
        format_func=model_label,
        key=f"{key_prefix}_tier{tier}_model",
    )


def call_router(prompt: str, override_tier=None, allow_override=False) -> dict:
    """Send a prompt to the router. Routing config comes from the ADMIN POLICY
    (stored server-side) — the caller does not send models/threshold/budget.
    override_tier is only honored by the backend when allow_override=True (admin test bench)."""
    payload = {"prompt": prompt, "username": AUTH.get("username", "unknown")}
    if allow_override and override_tier:
        payload["override_tier"] = override_tier
        payload["allow_override"] = True
    return _signed_post(ROUTER_URL, payload, timeout=120)


# ---------- Governance policy (admin sets it; router enforces it) ----------
POLICY_TABLE = os.getenv("POLICY_TABLE", "EscalationRouterPolicy")


def load_policy() -> dict:
    """Read the active governance policy from DynamoDB (or defaults if none set)."""
    defaults = {
        "tier_models": {"1": DEFAULT_TIER_MODELS[1], "2": DEFAULT_TIER_MODELS[2], "3": DEFAULT_TIER_MODELS[3]},
        "confidence_threshold": 0.7,
        "budget_cap": 1.0,
        "max_tier": 3,
    }
    try:
        dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
        item = dynamodb.Table(POLICY_TABLE).get_item(Key={"policy_id": "active"}).get("Item")
        if not item:
            return defaults
        return {
            "tier_models": {k: v for k, v in item.get("tier_models", defaults["tier_models"]).items()},
            "confidence_threshold": float(item.get("confidence_threshold", 0.7)),
            "budget_cap": float(item.get("budget_cap", 1.0)),
            "max_tier": int(item.get("max_tier", 3)),
        }
    except Exception as e:
        st.warning(f"Could not load policy (using defaults): {e}")
        return defaults


def save_policy(tier_models: dict, confidence_threshold: float, budget_cap: float, max_tier: int) -> None:
    """Write the active governance policy (admin only)."""
    from decimal import Decimal
    dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
    dynamodb.Table(POLICY_TABLE).put_item(Item={
        "policy_id": "active",
        "tier_models": tier_models,
        "confidence_threshold": Decimal(str(confidence_threshold)),
        "budget_cap": Decimal(str(budget_cap)),
        "max_tier": int(max_tier),
    })


def load_request_history() -> pd.DataFrame:
    try:
        dynamodb = boto3.resource("dynamodb", region_name=AWS_REGION)
        table = dynamodb.Table(REQUESTS_TABLE)
        response = table.scan(Limit=200)
        items = response.get("Items", [])
        if not items:
            return pd.DataFrame()
        df = pd.DataFrame(items)
        df["total_cost"] = df["total_cost"].astype(float)
        df["latency_seconds"] = df["latency_seconds"].astype(float)
        df["total_tokens"] = df["total_tokens"].astype(int)
        df["final_tier"] = df["final_tier"].astype(int)
        return df.sort_values("timestamp", ascending=False)
    except Exception as e:
        st.warning(f"Could not load request history: {e}")
        return pd.DataFrame()


# ============================================================
# HEADER
# ============================================================

# Header row: title on the left, signed-in user + logout on the right.
head_l, head_r = st.columns([3, 1])
with head_l:
    st.title("AI Governance Platform")
with head_r:
    if "auth" in st.session_state:
        badge = "Admin" if IS_ADMIN else "Viewer"
        st.markdown(
            f"<div style='text-align:right; margin-top:1rem;'>"
            f"<span style='color:#1d1d1f; font-weight:500;'>{AUTH['username']}</span><br/>"
            f"<span style='background:#f0f0f3; color:#6e6e73; font-size:0.75rem; "
            f"padding:2px 10px; border-radius:980px;'>{badge}</span></div>",
            unsafe_allow_html=True,
        )
        if st.button("Sign out", key="logout"):
            del st.session_state["auth"]
            st.rerun()

st.markdown(
    "<p style='font-size:1.35rem; color:#6e6e73; font-weight:400; margin-top:-0.5rem; letter-spacing:-0.01em;'>"
    "Intelligent model routing that cuts AI spend without cutting quality."
    "</p>",
    unsafe_allow_html=True,
)
st.markdown(
    "<p style='color:#86868b; font-size:0.9rem;'>Amazon Bedrock &nbsp;·&nbsp; Strands Agents SDK</p>",
    unsafe_allow_html=True,
)
st.write("")

# Two distinct experiences by role:
#  - Users (viewers): a chatbot + the cost comparison. No governance controls.
#  - Admins: the management console — set the model policy, metrics, savings, test bench.
NAV_PAGES = (
    ["Policy", "Metrics", "Savings", "Test Bench"] if IS_ADMIN
    else ["Chat", "Comparison"]
)
selected = st.radio("nav", NAV_PAGES, horizontal=True, label_visibility="collapsed", key="nav")
st.write("")

# ============================================================
# USER: CHAT (chatbot with governance insight)
# ============================================================
def render_routing_insight(m: dict):
    """Summary line + expandable step-by-step routing journey under a chat answer."""
    escalated = len(m["escalation_path"]) > 1
    verdict = m["classification"]["category"].upper()
    # Summary line — now says whether it escalated.
    if escalated:
        headline = f"Escalated to <b style='color:#1d1d1f;'>{m['final_model']}</b> after {len(m['escalation_path'])} tries"
    else:
        headline = f"Answered directly by <b style='color:#1d1d1f;'>{m['final_model']}</b>"
    st.markdown(
        f"<div style='background:#f0f0f3; border-radius:12px; padding:0.5rem 0.9rem; "
        f"margin-top:0.5rem; font-size:0.8rem; color:#6e6e73;'>"
        f"{headline} · classified {verdict} · "
        f"${m['total_cost_estimate']:.4f} · {m['latency_seconds']:.1f}s</div>",
        unsafe_allow_html=True,
    )

    # Expandable full journey: classifier verdict → each tier tried with its judge score.
    threshold = m.get("policy_applied", {}).get("confidence_threshold")
    with st.expander("See how it was routed"):
        st.markdown(
            f"**1. Classifier** read your question and rated it **{verdict}** — "
            f"so routing started at Tier {m['classification']['starting_tier']}."
        )
        st.markdown("**2. Answer + judge, tier by tier:**")
        path = m["escalation_path"]
        scores = m["confidence_scores"]
        for i, (model_name, score) in enumerate(zip(path, scores)):
            is_last = i == len(path) - 1
            if is_last:
                if m.get("budget_exceeded"):
                    outcome = "🟠 budget cap reached — stopped here"
                elif threshold is not None and score < threshold:
                    outcome = "🔵 top tier reached — returned best available"
                else:
                    outcome = "🟢 accepted — judge score met the bar"
            else:
                outcome = "🔴 below the bar — escalated to the next tier"
            bar = "".join("▰" if (j / 20) < score else "▱" for j in range(20))
            st.markdown(
                f"&nbsp;&nbsp;**{model_name}** — judge score `{score:.2f}` &nbsp; {bar} &nbsp; {outcome}",
                unsafe_allow_html=True,
            )
        if threshold is not None:
            st.caption(
                f"Acceptance threshold: {threshold:.2f}. An answer is accepted when the "
                f"independent judge scores it at or above this; otherwise the router escalates."
            )


if selected == "Chat":
    st.markdown("### Ask anything")
    st.markdown(
        "<p style='color:#6e6e73;'>Your question is automatically routed to the most "
        "cost-effective model that can answer it well.</p>",
        unsafe_allow_html=True,
    )

    if "chat_history" not in st.session_state:
        st.session_state["chat_history"] = []

    # Replay history
    for turn in st.session_state["chat_history"]:
        with st.chat_message("user"):
            st.write(turn["prompt"])
        with st.chat_message("assistant"):
            st.write(turn["response"])
            render_routing_insight(turn["meta"])

    prompt = st.chat_input("Type your question…", disabled=not ROUTER_URL)
    if prompt:
        with st.chat_message("user"):
            st.write(prompt)
        with st.chat_message("assistant"):
            with st.spinner("Thinking…"):
                result = call_router(prompt)  # policy-governed; no model choice sent
            st.write(result["response"])
            render_routing_insight(result)
        st.session_state["chat_history"].append(
            {"prompt": prompt, "response": result["response"], "meta": result}
        )

# ============================================================
# TAB 1: NAIVE vs GOVERNED (the headline demo)
# ============================================================
if selected == "Comparison":
    st.markdown("### Same answer. A fraction of the cost.")
    st.markdown("One prompt, two approaches — see what intelligent routing saves.")

    example_prompts = {
        "Simple factual question": "What is the capital of France?",
        "Moderate reasoning task": "Explain the difference between REST and GraphQL APIs in 3 bullet points.",
        "Complex analysis": "Analyze the trade-offs between microservices and monolithic architectures for a government agency migrating legacy systems.",
    }

    col1, col2 = st.columns([2, 1])
    with col1:
        def _update_prompt():
            st.session_state["compare_prompt"] = example_prompts[st.session_state["compare_example"]]

        if "compare_prompt" not in st.session_state:
            st.session_state["compare_prompt"] = list(example_prompts.values())[0]

        st.selectbox(
            "Try a sample prompt:",
            list(example_prompts.keys()),
            key="compare_example",
            on_change=_update_prompt,
        )
        prompt = st.text_area("Prompt:", height=100, key="compare_prompt")
    with col2:
        st.markdown("**How it works:**")
        st.markdown("- **Without routing** sends every prompt to the most capable (most expensive) model")
        st.markdown("- **With routing** starts at the right tier and escalates only if a judge model rates the answer too low")
        st.markdown("- Both give quality answers — routing just spends less to get there")

    if st.button("Run Comparison", type="primary", disabled=not ROUTER_URL, key="compare_btn"):
        col_naive, col_governed = st.columns(2)

        with col_naive:
            st.markdown("### Without routing")
            with st.spinner("Calling the top-tier model directly..."):
                naive = call_router(prompt, override_tier=3, allow_override=True)

            st.metric("Model Used", naive["final_model"])
            m1, m2 = st.columns(2)
            with m1:
                st.metric("Cost", f"${naive['total_cost_estimate']:.4f}")
            with m2:
                st.metric("Tokens", naive["tokens_used"]["total"])
            st.markdown("**Response:**")
            st.info(naive["response"][:600] + ("..." if len(naive["response"]) > 600 else ""))

        with col_governed:
            st.markdown("### With routing")
            with st.spinner("Routing through tiers..."):
                governed = call_router(prompt)  # uses the active admin policy

            st.metric("Model Used", governed["final_model"])
            m1, m2 = st.columns(2)
            with m1:
                st.metric("Cost", f"${governed['total_cost_estimate']:.4f}")
            with m2:
                st.metric("Tokens", governed["tokens_used"]["total"])
            st.markdown("**Response:**")
            st.success(governed["response"][:600] + ("..." if len(governed["response"]) > 600 else ""))
            st.caption(f"Escalation: {' → '.join(governed['escalation_path'])}")

        st.markdown("---")
        savings_pct = ((naive["total_cost_estimate"] - governed["total_cost_estimate"]) / naive["total_cost_estimate"]) * 100 if naive["total_cost_estimate"] > 0 else 0
        savings_multiplier = naive["total_cost_estimate"] / governed["total_cost_estimate"] if governed["total_cost_estimate"] > 0 else 0

        st.markdown("### The Bottom Line")
        r1, r2, r3, r4 = st.columns(4)
        with r1:
            st.metric("Cost Savings", f"${naive['total_cost_estimate'] - governed['total_cost_estimate']:.4f}", f"-{savings_pct:.0f}%")
        with r2:
            st.metric("Cheaper Multiple", f"{savings_multiplier:.1f}x")
        with r3:
            daily_naive = naive["total_cost_estimate"] * 10000
            daily_gov = governed["total_cost_estimate"] * 10000
            st.metric("Daily @ 10K prompts", f"${daily_naive:.0f}", f"→ ${daily_gov:.2f} with routing", delta_color="off")
        with r4:
            monthly_savings = (daily_naive - daily_gov) * 30
            st.metric("Monthly Savings", f"${monthly_savings:,.0f}")

# ============================================================
# ADMIN: POLICY (set the org-wide routing policy the chatbot inherits)
# ============================================================
if selected == "Policy":
    st.markdown("### Governance Policy")
    st.markdown(
        "<p style='color:#6e6e73;'>Set the models, budget, and quality bar for the whole "
        "organization. Everyone's chatbot inherits this — users cannot override it.</p>",
        unsafe_allow_html=True,
    )

    current = load_policy()

    st.markdown("<p style='font-weight:600; color:#1d1d1f; margin-bottom:0.25rem;'>Models per tier</p>", unsafe_allow_html=True)
    st.markdown("<p style='color:#86868b; font-size:0.9rem; margin-top:0;'>A classifier picks the starting tier; a judge scores each answer and escalates when it falls short.</p>", unsafe_allow_html=True)

    tier_accents = {1: "#34c759", 2: "#0071e3", 3: "#af52de"}
    tier_captions = {1: "Cheapest · first attempt", 2: "Mid-tier · escalation", 3: "Flagship · last resort"}
    tcol1, tcol2, tcol3 = st.columns(3)
    tier_models = {}
    for tier, tcol in zip((1, 2, 3), (tcol1, tcol2, tcol3)):
        with tcol:
            st.markdown(
                f"<div style='display:flex; align-items:center; gap:0.5rem; margin-bottom:0.4rem;'>"
                f"<span style='width:10px; height:10px; border-radius:50%; background:{tier_accents[tier]}; display:inline-block;'></span>"
                f"<span style='font-weight:600; color:#1d1d1f;'>Tier {tier}</span></div>"
                f"<p style='color:#86868b; font-size:0.8rem; margin:0 0 0.5rem 0;'>{tier_captions[tier]}</p>",
                unsafe_allow_html=True,
            )
            ids = list(MODEL_CATALOG.keys())
            cur_id = current["tier_models"].get(str(tier), DEFAULT_TIER_MODELS[tier])
            cur_idx = ids.index(cur_id) if cur_id in ids else ids.index(DEFAULT_TIER_MODELS[tier])
            chosen = st.selectbox(
                f"Tier {tier} model", ids, index=cur_idx,
                format_func=model_label, key=f"policy_tier{tier}_model",
                label_visibility="collapsed",
            )
            tier_models[str(tier)] = chosen

    st.write("")
    pc1, pc2 = st.columns(2)
    with pc1:
        st.markdown("**Per-request budget cap**")
        budget_dial(st.session_state.get("policy_budget", current["budget_cap"]), max_value=5.0)
        budget_cap = st.slider("Drag to set the budget", 0.05, 5.0, current["budget_cap"], 0.05, key="policy_budget",
                               help="Escalation stops once a single request hits this spend.")
    with pc2:
        st.markdown("**Quality & tiers**")
        confidence_threshold = st.slider("Judge acceptance threshold", 0.0, 1.0, current["confidence_threshold"], 0.05, key="policy_conf",
                                         help="Minimum judge score to accept an answer. Higher = stricter = more escalation.")
        max_tier = st.selectbox("Max escalation tier", [1, 2, 3], index=current["max_tier"] - 1, key="policy_maxtier")

    st.write("")
    if st.button("Save as active policy", type="primary", disabled=not IS_ADMIN):
        try:
            save_policy(tier_models, confidence_threshold, budget_cap, max_tier)
            st.success("Policy saved. Every new request — including all chatbot traffic — now uses these settings.")
        except Exception as e:
            st.error(f"Could not save policy: {e}")

    st.caption("This is the single source of truth for routing. The router ignores any model/budget "
               "settings sent in a request — only this saved policy applies.")

# ============================================================
# ADMIN: TEST BENCH (run a prompt, inspect full routing detail)
# ============================================================
if selected == "Test Bench":
    st.markdown("### Test Bench")
    st.markdown(
        "<p style='color:#6e6e73;'>Run a prompt against the active policy and inspect exactly how "
        "it routed. Optionally force a tier to preview a specific model.</p>",
        unsafe_allow_html=True,
    )

    override = st.selectbox("Force a tier (optional)", [None, 1, 2, 3], index=0, key="tb_override",
                            help="Admin-only: skip routing and send straight to a specific tier.")
    prompt = st.text_area("Prompt", height=140, placeholder="e.g. Analyze the trade-offs between…", key="tb_prompt")

    if st.button("Run", type="primary", disabled=not ROUTER_URL):
        if not prompt.strip():
            st.warning("Enter a prompt first.")
        else:
            with st.spinner("Routing…"):
                result = call_router(prompt, override_tier=override, allow_override=bool(override))

            st.success(f"Resolved at Tier {result['final_tier']} ({result['final_model']})")
            st.markdown("#### Response")
            st.write(result["response"])

            m1, m2, m3 = st.columns(3)
            with m1:
                st.metric("Cost", f"${result['total_cost_estimate']:.4f}")
                st.metric("Latency", f"{result['latency_seconds']:.2f}s")
            with m2:
                st.metric("Total Tokens", result["tokens_used"]["total"])
                st.metric("Classifier Verdict", result["classification"]["category"].upper())
            with m3:
                st.metric("Final Tier", result["final_tier"])
                if result["budget_exceeded"]:
                    st.warning("Budget cap reached!")

            path_str = " → ".join(result["escalation_path"])
            judge_str = " → ".join([f"{c:.2f}" for c in result["confidence_scores"]])
            applied = result.get("policy_applied", {})
            st.code(
                f"Classifier verdict:  {result['classification']['category'].upper()} "
                f"(start at Tier {result['classification']['starting_tier']})\n"
                f"Models tried:        {path_str}\n"
                f"Judge scores:        {judge_str}\n"
                f"Active policy:       {applied.get('tier_models', {})}\n"
                f"Accept threshold:    {applied.get('confidence_threshold', '?')}"
            )

# ============================================================
# TAB 4: SAVINGS CALCULATOR
# ============================================================
if selected == "Savings":
    st.markdown("### Enterprise Savings Calculator")
    st.markdown("Model your organization's AI spend before and after governance.")

    col1, col2 = st.columns(2)

    with col1:
        st.markdown("#### Your Organization")
        users = st.number_input("Number of AI-enabled users", min_value=1, value=500, step=50)
        prompts_per_user_per_day = st.number_input("Prompts per user per day", min_value=1, value=40, step=5)
        workdays_per_month = st.number_input("Working days per month", min_value=1, value=22, step=1)
        avg_tokens_per_prompt = st.number_input("Avg tokens per prompt (input + output)", min_value=100, value=2000, step=100)

    with col2:
        st.markdown("#### Governance Assumptions")
        tier1_resolution = st.slider("Tier 1 resolution rate (%)", 0, 100, 60, 5) / 100
        tier2_resolution = st.slider("Tier 2 resolution rate (of remainder) (%)", 0, 100, 70, 5) / 100
        st.caption(f"Result: {tier1_resolution*100:.0f}% at Tier 1 · {(1-tier1_resolution)*tier2_resolution*100:.0f}% at Tier 2 · {(1-tier1_resolution)*(1-tier2_resolution)*100:.0f}% at Tier 3")

    total_prompts = users * prompts_per_user_per_day * workdays_per_month
    total_tokens = total_prompts * avg_tokens_per_prompt

    # Blended per-token rates (avg of input/output at 50/50 split)
    nova_rate = (0.0008 + 0.0032) / 2 / 1000
    sonnet_rate = (0.003 + 0.015) / 2 / 1000
    opus_rate = (0.005 + 0.025) / 2 / 1000

    naive_cost = total_tokens * opus_rate  # Everything on Opus

    governed_cost = (
        total_tokens * tier1_resolution * nova_rate
        + total_tokens * (1 - tier1_resolution) * tier2_resolution * sonnet_rate
        + total_tokens * (1 - tier1_resolution) * (1 - tier2_resolution) * opus_rate
    )

    savings = naive_cost - governed_cost
    savings_pct = (savings / naive_cost) * 100 if naive_cost > 0 else 0

    st.markdown("---")
    st.markdown("### Monthly Cost Projection")

    r1, r2, r3, r4 = st.columns(4)
    with r1:
        st.metric("Total Prompts / mo", f"{total_prompts:,}")
    with r2:
        st.metric("Total Tokens / mo", f"{total_tokens/1_000_000:.1f}M")
    with r3:
        st.metric("Without Routing", f"${naive_cost:,.0f}", "(top model only)")
    with r4:
        st.metric("With Routing", f"${governed_cost:,.0f}", f"-{savings_pct:.0f}%", delta_color="inverse")

    st.markdown("### What You Save")
    s1, s2, s3 = st.columns(3)
    with s1:
        st.metric("Monthly Savings", f"${savings:,.0f}")
    with s2:
        st.metric("Annual Savings", f"${savings*12:,.0f}")
    with s3:
        annual_savings = savings * 12
        median_salary = 130000
        st.metric("Equivalent Headcount", f"~{annual_savings/median_salary:.1f} engineers")

    st.markdown("### Cost Breakdown")
    breakdown_df = pd.DataFrame({
        "Approach": ["Without Routing", "With Routing"],
        "Monthly Cost": [naive_cost, governed_cost],
    })
    st.bar_chart(breakdown_df.set_index("Approach"))

    st.info(
        f"**Assumption:** Governance targets 60%+ Tier 1 resolution (per spec success criteria). "
        f"Adjust the sliders to model your workload mix. Real deployments typically see 40-60% total cost reduction."
    )

# ============================================================
# TAB 5: LIVE DASHBOARD
# ============================================================
if selected == "Metrics":
    st.markdown("### Live Metrics from AWS")

    if not ROUTER_URL:
        st.info("Deploy the stack first to enable the dashboard.")
    else:
        st.markdown("#### Usage & Cost Overview")
        st.caption("Across all logged requests.")
        df = load_request_history()

        if df.empty:
            st.info("No requests yet. Ask a question on the Chat page (as a viewer) to start populating metrics.")
        else:
            # Baseline = the CURRENT top-tier model in the active policy (not hardcoded),
            # so "savings" stays accurate if an admin changes which model is the ceiling.
            _policy = load_policy()
            top_model_id = _policy["tier_models"].get(str(_policy["max_tier"]), DEFAULT_TIER_MODELS[3])
            top_model = MODEL_CATALOG.get(top_model_id, MODEL_CATALOG[DEFAULT_TIER_MODELS[3]])
            top_blended_per_1k = (top_model["in"] + top_model["out"]) / 2

            total_spend = df["total_cost"].sum()
            baseline_spend = (df["total_tokens"].astype(float) / 1000 * top_blended_per_1k).sum()
            savings = baseline_spend - total_spend
            savings_pct = (savings / baseline_spend * 100) if baseline_spend > 0 else 0

            m1, m2, m3, m4 = st.columns(4)
            with m1:
                st.metric("Total Requests", len(df))
            with m2:
                st.metric("Total Spend", f"${total_spend:.4f}")
            with m3:
                # Savings is good news → show as a positive green delta.
                # Explanation lives in the hover tooltip (ⓘ next to the label).
                st.metric(
                    "Saved by Routing", f"${savings:.4f}", f"{savings_pct:.0f}% cheaper",
                    help=(
                        f"${total_spend:.4f} actually spent vs. ${baseline_spend:.4f} if every "
                        f"request had gone to the current top-tier model ({top_model['label']}). "
                        f"Routing saved the difference."
                    ),
                )
            with m4:
                tier1_rate = (df["final_tier"] == 1).mean() * 100
                st.metric(
                    "Cheapest-Tier Rate", f"{tier1_rate:.0f}%",
                    help=(
                        "Share of requests handled by the cheapest model without escalating. "
                        "Higher is better — more prompts answered cheaply. Target 60%+."
                    ),
                )

            n1, n2 = st.columns(2)
            with n1:
                st.metric("Avg Cost / request", f"${df['total_cost'].mean():.4f}")
            with n2:
                st.metric("Avg Latency", f"{df['latency_seconds'].mean():.2f}s")

            c1, c2 = st.columns(2)
            with c1:
                st.markdown("**Which model answered**")
                tier_labels = {
                    1: "Nova Pro",
                    2: "Sonnet 4.6",
                    3: "Opus 4.8",
                }
                tier_counts = df["final_tier"].value_counts().sort_index()
                tier_counts.index = tier_counts.index.map(lambda t: tier_labels.get(t, f"Tier {t}"))
                st.bar_chart(tier_counts)
            with c2:
                st.markdown("**Classifier verdicts (prompt difficulty)**")
                # Only the current EASY/MEDIUM/HARD scheme; ignore legacy categories
                # left over from the earlier classifier.
                valid = ["easy", "medium", "hard"]
                verdicts = df["classification"].str.lower()
                class_counts = verdicts[verdicts.isin(valid)].value_counts()
                class_counts.index = class_counts.index.str.upper()
                if class_counts.empty:
                    st.caption("No EASY/MEDIUM/HARD requests yet.")
                else:
                    st.bar_chart(class_counts)

            # --- Usage by user: focused table (prompt / model / cost / tokens), filterable ---
            st.markdown("**Usage by user**")
            usage = df.copy()
            if "username" not in usage.columns:
                usage["username"] = "unknown"
            usage["username"] = usage["username"].fillna("unknown")

            users = sorted(usage["username"].unique())
            picked = st.selectbox("Filter by user", ["All users"] + users, key="usage_user_filter")
            if picked != "All users":
                usage = usage[usage["username"] == picked]

            usage = usage.rename(columns={
                "username": "User",
                "prompt": "Prompt",
                "final_model": "Model",
                "total_cost": "Cost ($)",
                "total_tokens": "Tokens",
            })
            st.dataframe(
                usage[["User", "Prompt", "Model", "Cost ($)", "Tokens"]],
                use_container_width=True,
                hide_index=True,
            )
            fu1, fu2 = st.columns(2)
            with fu1:
                st.metric("Requests shown", len(usage))
            with fu2:
                st.metric("Total cost shown", f"${usage['Cost ($)'].sum():.4f}")

            st.markdown("**Recent Requests**")
            recent = df.head(10).copy()
            # Timestamps are stored as UTC epoch; display as UTC (audit-consistent).
            recent["Time (UTC)"] = pd.to_datetime(recent["timestamp"].astype(int), unit="s").dt.strftime("%b %d, %H:%M")
            # Older rows may predate username logging.
            if "username" not in recent.columns:
                recent["username"] = "unknown"
            recent["username"] = recent["username"].fillna("unknown")
            recent = recent.rename(columns={
                "username": "User",
                "prompt": "Prompt",
                "classification": "Verdict",
                "final_model": "Model",
                "total_cost": "Cost ($)",
                "latency_seconds": "Latency (s)",
                "total_tokens": "Tokens",
            })
            st.dataframe(
                recent[["Time (UTC)", "User", "Prompt", "Verdict", "Model", "Cost ($)", "Latency (s)", "Tokens"]],
                use_container_width=True,
                hide_index=True,
            )
