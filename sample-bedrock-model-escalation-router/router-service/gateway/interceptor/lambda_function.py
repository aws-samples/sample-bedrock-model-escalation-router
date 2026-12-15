"""AgentCore Gateway REQUEST interceptor (E16): verified caller identity → router headers.

The gateway (CUSTOM_JWT inbound authorization) relays standard model-API requests to the router
Runtime. This Lambda runs on every request, before the target call, and:

  1. verifies the bearer token itself — signature (the provider's published keys), issuer, expiry,
     client / audience, token type — the same checks the gateway makes, so identity never rests
     on unverified token contents (defense in depth if the gateway were ever misconfigured);
  2. applies the same access rule as the hosted UI: when REQUIRED_GROUP is set, the user must be
     in that group (Cognito `cognito:groups`);
  3. checks the request with the router's own request check (model_api_request: fields, model,
     messages, size limit) and answers a rejected request itself with the standard OpenAI error
     and status — the AgentCore Runtime replaces any non-2xx router response with its own 424,
     so the router's error message would not reach the client. Only standard Chat Completions
     requests reach the router (never the hosted UI's prompt payload, which carries its own user
     and session fields);
  4. always sets both router headers, replacing any client-sent copy:
       X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserId = the token's `sub` (the same identity the
         hosted UI uses for that user);
       X-Amzn-Bedrock-AgentCore-Runtime-Session-Id = a stable per-user session id (a hash), so a
         client can neither claim another identity nor choose which Runtime session it runs in;
     and (E17) X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserEmail = the user's email, for the
       router's requestMetadata labels only — from the token if it carries one, else looked up in
       the user pool by the verified identity (cached 5 minutes). Empty when unknown: a label, so a
       failed lookup never refuses the request. Never logged.

Fails closed: missing configuration, an unreachable identity provider, or any invalid token →
the request is refused (401 / 403) and never reaches the router. The token is verified before the
body is read. The body is passed through unchanged and never logged; tokens and claims are never
logged.

The request check and the size limit come from the router's code (model_api_request, config,
tokens — bundled at deploy) and the Runtime's tier settings (TIER_n_MODEL, MAX_ESCALATION_TIER,
copied into this function's environment at deploy), so they match the router's own check.

Configuration (Lambda environment):
  OIDC_DISCOVERY_URL  required — the same discovery URL as the gateway's authorizer
  ALLOWED_CLIENTS     comma-separated client ids (matched against `client_id`); and/or
  ALLOWED_AUDIENCE    comma-separated audiences (matched against `aud`). At least one is required.
  REQUIRED_GROUP      optional — group the user must belong to (as in the hosted UI)
  ALLOWED_ALGORITHMS  optional — default RS256 (Amazon Cognito)
  SESSION_ID_PREFIX   optional — default "router-user-"
  USER_POOL_ID        optional (E17) — user pool to look the email up in (only for its own tokens)
"""

import base64
import hashlib
import json
import logging
import os
import threading
import time
import urllib.request

import jwt
from jwt import PyJWKClient

import model_api_request   # the router's request check (bundled from agent/)

log = logging.getLogger()
log.setLevel(logging.INFO)

USER_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserId"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
EMAIL_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserEmail"   # E17: label only


def _list(name: str) -> list:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


DISCOVERY_URL = os.getenv("OIDC_DISCOVERY_URL", "")
ALLOWED_CLIENTS = _list("ALLOWED_CLIENTS")
ALLOWED_AUDIENCE = _list("ALLOWED_AUDIENCE")
REQUIRED_GROUP = os.getenv("REQUIRED_GROUP", "")
ALGORITHMS = _list("ALLOWED_ALGORITHMS") or ["RS256"]
SESSION_ID_PREFIX = os.getenv("SESSION_ID_PREFIX", "router-user-")
USER_POOL_ID = os.getenv("USER_POOL_ID", "")
EMAIL_TTL_SECONDS = 300
_emails = {}             # sub -> (email, expires at), per Lambda container
_cognito = []            # lazily created client

_provider = {}            # {"issuer", "jwks"} once discovery succeeds (per Lambda container)
_provider_lock = threading.Lock()


class Denied(Exception):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status, self.reason = status, reason


def _load_provider() -> dict:
    """Issuer and signing keys from the OIDC discovery document; cached for the container. On
    failure nothing is cached, so the next request retries (and this one is refused)."""
    if _provider:
        return _provider
    with _provider_lock:
        if not _provider:
            with urllib.request.urlopen(DISCOVERY_URL, timeout=5) as resp:   # https URL from config only
                doc = json.load(resp)
            _provider.update(issuer=doc["issuer"], jwks=PyJWKClient(doc["jwks_uri"], cache_keys=True))
    return _provider


def verify(authorization: str) -> dict:
    """Verified token claims, or Denied. Mirrors the gateway's checks; adds the UI's group rule."""
    if not DISCOVERY_URL.startswith("https://") or not (ALLOWED_CLIENTS or ALLOWED_AUDIENCE):
        raise Denied(403, "not_configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Denied(401, "missing_token")
    try:
        provider = _load_provider()
    except Exception as e:
        log.error("identity provider unavailable: %s", type(e).__name__)
        raise Denied(401, "provider_unavailable")
    try:
        key = provider["jwks"].get_signing_key_from_jwt(token.strip()).key
        claims = jwt.decode(token.strip(), key, algorithms=ALGORITHMS, issuer=provider["issuer"],
                            audience=ALLOWED_AUDIENCE or None,
                            options={"require": ["exp", "iat", "iss", "sub"], "verify_aud": bool(ALLOWED_AUDIENCE)})
    except Exception as e:
        raise Denied(401, f"invalid_token:{type(e).__name__}")
    if claims.get("token_use") not in (None, "access"):   # Cognito: API calls use access tokens
        raise Denied(401, "wrong_token_type")
    if ALLOWED_CLIENTS and claims.get("client_id") not in ALLOWED_CLIENTS:
        raise Denied(401, "client_not_allowed")
    if REQUIRED_GROUP and REQUIRED_GROUP not in (claims.get("cognito:groups") or []):
        raise Denied(403, "not_in_required_group")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise Denied(401, "no_subject")
    return claims


def session_id(issuer: str, sub: str) -> str:
    """Stable per-user Runtime session id (≥ 33 characters, as the Runtime requires)."""
    return SESSION_ID_PREFIX + hashlib.sha256(f"{issuer}|{sub}".encode()).hexdigest()[:40]


def user_email(claims: dict) -> str:
    """E17: the verified user's email for request labels, or "" (never raises, never refuses)."""
    if isinstance(claims.get("email"), str) and claims["email"]:
        return claims["email"]
    sub = claims["sub"]
    if not USER_POOL_ID or not str(claims.get("iss", "")).endswith("/" + USER_POOL_ID):
        return ""
    hit = _emails.get(sub)
    if hit and hit[1] > time.time():
        return hit[0]
    try:
        if not _cognito:
            import boto3   # in the Lambda runtime; only needed for the lookup
            _cognito.append(boto3.client("cognito-idp"))
        user = _cognito[0].admin_get_user(UserPoolId=USER_POOL_ID, Username=claims.get("username") or sub)
        attrs = {a["Name"]: a["Value"] for a in user.get("UserAttributes", [])}
        email = attrs.get("email", "") if attrs.get("sub") == sub else ""   # the same user, or nothing
    except Exception as e:
        log.info("email lookup failed reason=%s", type(e).__name__)
        return ""
    _emails[sub] = (email, time.time() + EMAIL_TTL_SECONDS)
    return email


_MESSAGES = {401: "Authentication required: send a valid access token for this endpoint.",
             403: "You are not allowed to use this endpoint."}


def _respond(status: int, body: dict) -> dict:
    """Answer the client directly (the router is not called)."""
    return {"interceptorOutputVersion": "1.0", "http": {"transformedGatewayResponse": {
        "statusCode": status, "contentType": "application/json",
        "body": base64.b64encode(json.dumps(body).encode()).decode()}}}


def _refuse(status: int) -> dict:
    code = "invalid_api_key" if status == 401 else "permission_denied"
    return _respond(status, {"error": {"message": _MESSAGES[status], "type": "authentication_error"
                                       if status == 401 else "permission_error", "param": None, "code": code}})


def check_request(body_b64) -> None:
    """The router's request check on the client's body; raises model_api_request.ApiError."""
    try:
        payload = json.loads(base64.b64decode(body_b64 or "", validate=True))
    except Exception:
        raise model_api_request.ApiError(400, "The request body must be a JSON object.", code="invalid_json")
    if not isinstance(payload, dict):
        raise model_api_request.ApiError(400, "The request body must be a JSON object.", code="invalid_json")
    model_api_request.check_context(model_api_request.parse_request(payload))


MODELS = {"object": "list", "data": [{"id": "router", "object": "model", "created": 0, "owned_by": "router"}]}


def lambda_handler(event, context):
    req = (event.get("http") or {}).get("gatewayRequest") or {}
    headers = {str(k).lower(): v for k, v in (req.get("headers") or {}).items()}
    method = str(req.get("httpMethod") or "").upper()
    where = f"{method} {str(req.get('path') or '').split('?')[0][:200]}"   # endpoint only, never content
    try:
        claims = verify(headers.get("authorization", ""))
    except Denied as d:
        log.info("refused status=%s reason=%s at=%s", d.status, d.reason, where)
        return _refuse(d.status)
    except Exception as e:   # any unexpected failure refuses the request (fail closed)
        log.error("refused status=401 reason=error:%s at=%s", type(e).__name__, where)
        return _refuse(401)
    if where.rstrip("/").endswith("/models"):
        # Clients list models before chatting (OpenAI GET /v1/models; the gateway hands it to the
        # interceptor as POST /v1/models, seen live 2026-12-15): this endpoint serves one, `router`.
        log.info("models at=%s", where)
        return _respond(200, MODELS)
    try:
        check_request(req.get("body"))
    except model_api_request.ApiError as e:
        log.info("rejected status=%s reason=%s param=%s at=%s", e.status, e.code or e.type, e.param, where)
        return _respond(e.status, e.body())
    except Exception as e:   # the check itself failed: do not pass an unchecked request on
        log.error("rejected status=500 reason=error:%s", type(e).__name__)
        return _respond(500, {"error": {"message": "The request could not be checked. Retry later.",
                                        "type": "server_error", "param": None, "code": "server_error"}})
    out = {USER_HEADER: claims["sub"], SESSION_HEADER: session_id(claims["iss"], claims["sub"]),
           EMAIL_HEADER: user_email(claims)}   # always set: a client copy is replaced, even when empty
    transformed = {"headers": out, "body": req["body"]}   # body unchanged
    log.info("allowed at=%s", where)
    return {"interceptorOutputVersion": "1.0", "http": {"transformedGatewayRequest": transformed}}
