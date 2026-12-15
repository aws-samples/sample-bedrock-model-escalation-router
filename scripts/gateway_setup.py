"""E16: deploy / tear down the standard model endpoint (AgentCore Gateway in front of the router).

    python scripts/gateway_setup.py up      # create or update; idempotent
    python scripts/gateway_setup.py status
    python scripts/gateway_setup.py plan    # what `down` would delete (verified); deletes nothing
    python scripts/gateway_setup.py down    # delete only what `up` created and recorded

Called by scripts/deploy_gateway.sh (preflight, confirmation, venv). Separate from the router and
hosted-UI deploys: it never modifies the router Runtime, the Memory resource, the UI stack, the
UI's Cognito app client, or any user. What it creates (all named GATEWAY_NAME*, default router-gw):

  Cognito app client  <name>-api in the UI's user pool — public client, browser sign-in
                      (authorization code + PKCE), callback on localhost only; users and the
                      access group are the UI's (same people, same `sub`)
  Lambda              <name>-interceptor (gateway/interceptor, bundled with the router's request
                      check from agent/) + its role (CloudWatch Logs only)
  IAM role            <name>-role — the gateway's role: invoke the interceptor, and
                      InvokeAgentRuntime on the router only
  Gateway             <name> — CUSTOM_JWT (this pool, the -api client), REQUEST interceptor
  Gateway target      router — inference provider → the router Runtime (SigV4 bedrock-agentcore)

Security order (fixed): the gateway is created with no target, an anonymous request must be
refused by the gateway's authorizer (401 + WWW-Authenticate: Bearer) before the router target is
added, and is checked again after. Configuration comes from the environment (see deploy_gateway.sh).

How resources are identified (as scripts/destroy_all.sh does for the Runtime and Memory): `up`
records the ids it creates in gateway/.deployed.json (local, not committed). `down` and `plan`
use only that record — or an explicit GATEWAY_ID=... — never a lookup by name, and check each
resource before deleting anything: it is in this account and region, carries this project's
tags, the gateway's role, interceptor and app client are the recorded ones, and its targets point
at the recorded router Runtime. Any mismatch stops before the first deletion. `up` adopts an
existing resource of the expected name only if it carries this project's tags.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from urllib.parse import quote

import boto3
from botocore.exceptions import ClientError

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INTERCEPTOR_DIR = os.path.join(ROOT, "gateway", "interceptor")
BUILD_DIR = os.path.join(ROOT, "gateway", "build")
AGENT_DIR = os.path.join(ROOT, "agent")
# The router's request check, bundled into the interceptor (standard library + these files only).
SHARED_MODULES = ("model_api_request.py", "config.py", "tokens.py")
# Runtime settings the request check depends on (the size limit follows the tier models and the
# escalation ceiling); copied from the router Runtime so both checks agree.
ROUTING_ENV = ("TIER_1_MODEL", "TIER_2_MODEL", "TIER_3_MODEL", "MAX_ESCALATION_TIER")

RECORD = os.path.join(ROOT, "gateway", ".deployed.json")

REGION = os.environ["AWS_REGION"]
NAME = os.environ.get("GATEWAY_NAME", "router-gw")
POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")      # required by `up` (and `status`)
RUNTIME_ARN = os.environ.get("AGENT_RUNTIME_ARN", "")     # required by `up` (and `status`)
KEEP_LOGS = os.environ.get("KEEP_LOGS", "0") == "1"
REQUIRED_GROUP = os.environ.get("COGNITO_REQUIRED_GROUP", "")
CALLBACK_PORT = int(os.environ.get("API_TOKEN_CALLBACK_PORT", "8976"))
REFRESH_HOURS = int(os.environ.get("API_REFRESH_TOKEN_HOURS", "12"))

USER_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserId"
SESSION_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id"
EMAIL_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserEmail"   # E17: label only
TAGS = {"Project": "model-router", "Component": "model-api-gateway"}
TARGET = "router"
MODEL = "router"

sess = boto3.Session(region_name=REGION)
ACCOUNT = sess.client("sts").get_caller_identity()["Account"]
iam, lam, cog = sess.client("iam"), sess.client("lambda"), sess.client("cognito-idp")
ctl, logs = sess.client("bedrock-agentcore-control"), sess.client("logs")

FN = f"{NAME}-interceptor"
FN_ROLE = f"{NAME}-interceptor-role"
GW_ROLE = f"{NAME}-role"
CLIENT = f"{NAME}-api"
DISCOVERY = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL_ID}/.well-known/openid-configuration"


class Stop(SystemExit):
    """Refuse to continue (nothing further is created or deleted)."""

    def __init__(self, msg):
        super().__init__("STOP: " + msg)


def step(msg):
    print(f"==> {msg}", flush=True)


def info(msg):
    print(f"    {msg}", flush=True)


def wait(fn, ok, label, timeout=900):
    t0 = time.time()
    while True:
        status = fn()
        if status in ok:
            return status
        if "FAIL" in str(status):
            raise RuntimeError(f"{label}: {status}")
        if time.time() - t0 > timeout:
            raise TimeoutError(f"{label} still {status}")
        time.sleep(5)


# --- the deploy record ------------------------------------------------------------------------
def load_record() -> dict:
    """The ids `up` recorded; {} if none. A record for another account or region is refused."""
    if not os.path.exists(RECORD):
        return {}
    with open(RECORD) as f:
        rec = json.load(f)
    if (rec.get("account"), rec.get("region")) != (ACCOUNT, REGION):
        raise Stop(f"{RECORD} records a gateway in account {rec.get('account')} / {rec.get('region')}, but your "
                   f"credentials and region are {ACCOUNT} / {REGION}. Use the matching credentials and region.")
    return rec


def save_record(**fields):
    rec = load_record()
    rec.update(account=ACCOUNT, region=REGION, name=NAME, **fields)
    os.makedirs(os.path.dirname(RECORD), exist_ok=True)
    tmp = RECORD + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, indent=2)
    os.replace(tmp, RECORD)


def ours(tags: dict) -> bool:
    return all((tags or {}).get(k) == v for k, v in TAGS.items())


def _missing(e: ClientError) -> bool:
    return e.response["Error"]["Code"] in ("ResourceNotFoundException", "NoSuchEntity", "NoSuchEntityException")


def role_is_ours(name) -> bool:
    return ours({t["Key"]: t["Value"] for t in iam.list_role_tags(RoleName=name).get("Tags", [])})


def function_is_ours(arn) -> bool:
    return ours(lam.list_tags(Resource=arn).get("Tags", {}))


def gateway_is_ours(gw) -> bool:
    return ours(ctl.list_tags_for_resource(resourceArn=gw["gatewayArn"]).get("tags", {}))


# --- finders for `up` (the record first; a same-named resource only if it carries our tags) ----
def find_client():
    rec_id = load_record().get("client_id")
    for page in cog.get_paginator("list_user_pool_clients").paginate(UserPoolId=POOL_ID, MaxResults=60):
        for c in page["UserPoolClients"]:
            if c["ClientId"] == rec_id or (not rec_id and c["ClientName"] == CLIENT):
                return c["ClientId"]
    return None


def find_gateway():
    gid = load_record().get("gateway_id")
    if gid:
        try:
            return ctl.get_gateway(gatewayIdentifier=gid)
        except ClientError as e:
            if not _missing(e):
                raise
            return None
    for page in ctl.get_paginator("list_gateways").paginate():
        for g in page.get("items", []):
            if g["name"] == NAME:
                gw = ctl.get_gateway(gatewayIdentifier=g["gatewayId"])
                if not gateway_is_ours(gw):
                    raise Stop(f"a gateway named {NAME} ({gw['gatewayId']}) exists that this script did not "
                               "create (no project tags). Set GATEWAY_NAME to another name.")
                return gw
    return None


def find_target(gateway_id):
    for t in ctl.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", []):
        if t["name"] == TARGET:
            return t["targetId"]
    return None


def gateway_base(gw) -> str:
    url = gw["gatewayUrl"].rstrip("/")
    return url.split("/mcp")[0] if "/mcp" in url else url


# --- pieces -----------------------------------------------------------------------------------
def ensure_role(name, service, policy, source_arn=None, record_as=None):
    stmt = {"Effect": "Allow", "Principal": {"Service": service}, "Action": "sts:AssumeRole"}
    if source_arn:
        stmt["Condition"] = {"StringEquals": {"aws:SourceAccount": ACCOUNT}, "ArnLike": {"aws:SourceArn": source_arn}}
    trust = json.dumps({"Version": "2012-10-17", "Statement": [stmt]})
    try:
        arn = iam.create_role(RoleName=name, AssumeRolePolicyDocument=trust,
                              Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()])["Role"]["Arn"]
        created = True
    except iam.exceptions.EntityAlreadyExistsException:
        if not role_is_ours(name):
            raise Stop(f"an IAM role named {name} exists that this script did not create (no project tags). "
                       "Set GATEWAY_NAME to another name.")
        arn = iam.get_role(RoleName=name)["Role"]["Arn"]
        iam.update_assume_role_policy(RoleName=name, PolicyDocument=trust)
        created = False
    if record_as:
        save_record(**{record_as: name})
    iam.put_role_policy(RoleName=name, PolicyName=f"{name}-policy", PolicyDocument=json.dumps(policy))
    return arn, created


def ensure_client() -> str:
    callback = f"http://localhost:{CALLBACK_PORT}/callback"
    cfg = dict(
        UserPoolId=POOL_ID, ClientName=CLIENT,
        ExplicitAuthFlows=["ALLOW_REFRESH_TOKEN_AUTH"],
        AllowedOAuthFlowsUserPoolClient=True, AllowedOAuthFlows=["code"], AllowedOAuthScopes=["openid"],
        CallbackURLs=[callback], LogoutURLs=[callback], SupportedIdentityProviders=["COGNITO"],
        AccessTokenValidity=60, IdTokenValidity=60, RefreshTokenValidity=REFRESH_HOURS * 60,
        TokenValidityUnits={"AccessToken": "minutes", "IdToken": "minutes", "RefreshToken": "minutes"},
        EnableTokenRevocation=True, PreventUserExistenceErrors="ENABLED")
    cid = find_client()
    if cid:
        cog.update_user_pool_client(ClientId=cid, **cfg)
        info(f"app client {CLIENT}: updated")
    else:
        cid = cog.create_user_pool_client(GenerateSecret=False, **cfg)["UserPoolClient"]["ClientId"]
        info(f"app client {CLIENT}: created (public, browser sign-in, callback {callback})")
    save_record(client_id=cid, pool_id=POOL_ID)
    return cid


def build_interceptor_zip() -> bytes:
    os.makedirs(BUILD_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=BUILD_DIR) as pkg:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--target", pkg,
                        "--platform", "manylinux2014_aarch64", "--python-version", "3.12",
                        "--implementation", "cp", "--only-binary=:all:",
                        "-r", os.path.join(INTERCEPTOR_DIR, "requirements.txt")], check=True)
        out = os.path.join(BUILD_DIR, "interceptor.zip")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(pkg):
                for fn in files:
                    full = os.path.join(root, fn)
                    z.write(full, os.path.relpath(full, pkg))
            z.write(os.path.join(INTERCEPTOR_DIR, "lambda_function.py"), "lambda_function.py")
            for name in SHARED_MODULES:   # the router's own request check, not a copy
                z.write(os.path.join(AGENT_DIR, name), name)
    with open(out, "rb") as f:
        return f.read()


def ensure_interceptor(client_id: str) -> str:
    role_arn, created = ensure_role(FN_ROLE, "lambda.amazonaws.com", {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
         "Resource": [f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/{FN}",
                      f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/lambda/{FN}:*"]},
        # E17: read the signed-in user's email for request labels — this pool only.
        {"Effect": "Allow", "Action": ["cognito-idp:AdminGetUser"],
         "Resource": [f"arn:aws:cognito-idp:{REGION}:{ACCOUNT}:userpool/{POOL_ID}"]}]},
        record_as="function_role")
    if created:
        time.sleep(10)   # a new role takes a moment before Lambda accepts it
    routing = runtime_routing_env()
    info("request check uses the router's tier settings: " + (", ".join(f"{k}={v}" for k, v in routing.items())
                                                              or "defaults"))
    env = {"Variables": {"OIDC_DISCOVERY_URL": DISCOVERY, "ALLOWED_CLIENTS": client_id,
                         "REQUIRED_GROUP": REQUIRED_GROUP, "USER_POOL_ID": POOL_ID, **routing}}
    code = build_interceptor_zip()
    try:
        for attempt in range(6):
            try:
                lam.create_function(FunctionName=FN, Runtime="python3.12", Architectures=["arm64"],
                                    Role=role_arn, Handler="lambda_function.lambda_handler",
                                    Code={"ZipFile": code}, Timeout=10, MemorySize=256,
                                    Environment=env, Tags=TAGS)
                info(f"Lambda {FN}: created")
                break
            except lam.exceptions.InvalidParameterValueException:
                if attempt == 5:
                    raise
                time.sleep(10)
    except lam.exceptions.ResourceConflictException:
        if not function_is_ours(lam.get_function(FunctionName=FN)["Configuration"]["FunctionArn"]):
            raise Stop(f"a Lambda function named {FN} exists that this script did not create (no project "
                       "tags). Set GATEWAY_NAME to another name.")
        lam.update_function_code(FunctionName=FN, ZipFile=code)
        lam.get_waiter("function_updated_v2").wait(FunctionName=FN)
        lam.update_function_configuration(FunctionName=FN, Role=role_arn, Environment=env, Timeout=10)
        info(f"Lambda {FN}: updated")
    save_record(function=FN)
    lam.get_waiter("function_updated_v2").wait(FunctionName=FN)
    return lam.get_function(FunctionName=FN)["Configuration"]["FunctionArn"]


def ensure_gateway_role(fn_arn: str) -> str:
    arn, created = ensure_role(GW_ROLE, "bedrock-agentcore.amazonaws.com", {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": ["lambda:InvokeFunction"], "Resource": [fn_arn]},
        {"Effect": "Allow", "Action": ["bedrock-agentcore:InvokeAgentRuntime"],
         "Resource": [RUNTIME_ARN, RUNTIME_ARN + "/*"]}]},
        source_arn=f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{NAME}-*", record_as="gateway_role")
    if created:
        time.sleep(10)
    return arn


def ensure_gateway(role_arn: str, fn_arn: str, client_id: str):
    cfg = dict(roleArn=role_arn, authorizerType="CUSTOM_JWT",
               authorizerConfiguration={"customJWTAuthorizer": {"discoveryUrl": DISCOVERY,
                                                                "allowedClients": [client_id]}},
               interceptorConfigurations=[{"interceptor": {"lambda": {"arn": fn_arn}},
                                           "interceptionPoints": ["REQUEST"],
                                           "inputConfiguration": {"passRequestHeaders": True}}])
    gw = find_gateway()
    if gw:
        ctl.update_gateway(gatewayIdentifier=gw["gatewayId"], name=NAME, **cfg)
        info(f"gateway {NAME}: updated")
    else:
        gw = ctl.create_gateway(name=NAME, tags=TAGS, **cfg)
        info(f"gateway {NAME}: created")
    gid = gw["gatewayId"]
    save_record(gateway_id=gid)
    wait(lambda: ctl.get_gateway(gatewayIdentifier=gid)["status"], {"READY"}, "gateway")
    return ctl.get_gateway(gatewayIdentifier=gid)


def http(url, body, token=None, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers)


def require_anonymous_denied(base: str, when: str):
    """The gate's own refusal: 401 with a Bearer WWW-Authenticate challenge (not a bare 403/404)."""
    code, hdrs = http(base + "/inference/v1/chat/completions",
                      {"model": MODEL, "messages": [{"role": "user", "content": "ping"}]})
    challenge = next((v for k, v in hdrs.items() if k.lower() == "www-authenticate"), "")
    info(f"anonymous request ({when}) → HTTP {code}, WWW-Authenticate: {challenge[:60] or '-'}")
    if code != 401 or not challenge.lower().startswith("bearer"):
        raise SystemExit(f"STOP: the gateway is not refusing anonymous requests ({when}). Nothing further "
                         "is deployed; run `down` and investigate.")


def ensure_target(gateway_id: str):
    cfg = {"inference": {"provider": {
        "endpoint": f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/{quote(RUNTIME_ARN, safe='')}",
        "operations": [{"path": "/v1/chat/completions", "providerPath": "/invocations",
                        "models": [{"model": MODEL}]}]}}}
    creds = [{"credentialProviderType": "GATEWAY_IAM_ROLE",
              "credentialProvider": {"iamCredentialProvider": {"service": "bedrock-agentcore", "region": REGION}}}]
    meta = {"allowedRequestHeaders": [USER_HEADER, SESSION_HEADER, EMAIL_HEADER]}
    tid = find_target(gateway_id)
    if tid:
        ctl.update_gateway_target(gatewayIdentifier=gateway_id, targetId=tid, name=TARGET, targetConfiguration=cfg,
                                  credentialProviderConfigurations=creds, metadataConfiguration=meta)
        info(f"target {TARGET}: updated")
    else:
        tid = ctl.create_gateway_target(gatewayIdentifier=gateway_id, name=TARGET, targetConfiguration=cfg,
                                        credentialProviderConfigurations=creds,
                                        metadataConfiguration=meta)["targetId"]
        info(f"target {TARGET}: created")
    wait(lambda: ctl.get_gateway_target(gatewayIdentifier=gateway_id, targetId=tid)["status"], {"READY"}, "target")
    return tid


def _runtime():
    return ctl.get_agent_runtime(agentRuntimeId=RUNTIME_ARN.rsplit("/", 1)[-1])


def _runtime_allowlist() -> set:
    allow = (_runtime().get("requestHeaderConfiguration") or {}).get("requestHeaderAllowlist") or []
    return {h.lower() for h in allow}


def runtime_allows_identity_header() -> bool:
    return USER_HEADER.lower() in _runtime_allowlist()


def runtime_allows_email_header() -> bool:
    return EMAIL_HEADER.lower() in _runtime_allowlist()


def runtime_routing_env() -> dict:
    env = _runtime().get("environmentVariables") or {}
    return {k: env[k] for k in ROUTING_ENV if k in env}


def interceptor_routing_env():
    try:
        env = lam.get_function_configuration(FunctionName=FN).get("Environment", {}).get("Variables", {})
    except lam.exceptions.ResourceNotFoundException:
        return None
    return {k: env[k] for k in ROUTING_ENV if k in env}


# --- commands ---------------------------------------------------------------------------------
def up():
    load_record()   # refuses a record for another account or region
    step("Router Runtime: identity header allowed?")
    if not runtime_allows_identity_header():
        raise SystemExit(f"STOP: the router Runtime does not accept {USER_HEADER}; without it every API request "
                         "would be attributed to one default user. Redeploy the router first "
                         "(scripts/deploy_agentcore.sh adds it), then re-run.")
    info("yes")
    if not runtime_allows_email_header():   # E17: labels fall back to the user id; not a security issue
        info(f"note: the router Runtime does not accept {EMAIL_HEADER}; request labels will carry the user id "
             "instead of the email until the router is redeployed (scripts/deploy_agentcore.sh adds it)")
    step(f"Cognito app client for API callers (pool {POOL_ID})")
    client_id = ensure_client()
    step("Interceptor Lambda (verifies the token, sets identity + session headers)")
    fn_arn = ensure_interceptor(client_id)
    step("Gateway role (least privilege)")
    role_arn = ensure_gateway_role(fn_arn)
    step("Gateway (CUSTOM_JWT + REQUEST interceptor)")
    gw = ensure_gateway(role_arn, fn_arn, client_id)
    base = gateway_base(gw)
    step("Security gate: anonymous requests must be refused before the router target exists")
    if not find_target(gw["gatewayId"]):
        require_anonymous_denied(base, "before target")
    step("Router target (inference provider → router Runtime)")
    save_record(target_id=ensure_target(gw["gatewayId"]), runtime_arn=RUNTIME_ARN)
    require_anonymous_denied(base, "after target")
    step("Done")
    info(f"OpenAI base URL : {base}/inference/v1")
    info(f"Model           : {MODEL}")
    info(f"API key         : a user access token — scripts/get_api_token.py "
         f"(COGNITO_USER_POOL_ID={POOL_ID} API_CLIENT_ID={client_id})")


def status():
    gw = find_gateway()
    fn_env, rt_env = interceptor_routing_env(), runtime_routing_env()
    print(json.dumps({"gateway": gw and {"id": gw["gatewayId"], "status": gw["status"],
                                         "base_url": gateway_base(gw) + "/inference/v1"},
                      "target": gw and find_target(gw["gatewayId"]), "api_client": find_client(),
                      "runtime_allows_identity_header": runtime_allows_identity_header(),
                      "request_check_matches_router": None if fn_env is None else fn_env == rt_env},
                     indent=2))
    if fn_env is not None and fn_env != rt_env:
        print("The router's tier settings changed since the gateway was deployed; re-run "
              "scripts/deploy_gateway.sh so the gateway's request check matches.")


def resolve() -> dict:
    """What `down` would delete: the recorded resources (or GATEWAY_ID's), each checked against
    AWS. Raises Stop on any mismatch, before anything is deleted. {} when nothing is recorded."""
    rec = load_record()
    gid = os.environ.get("GATEWAY_ID") or rec.get("gateway_id")
    if not rec and not gid:
        return {}
    name = rec.get("name", NAME)
    pool, client, runtime = rec.get("pool_id"), rec.get("client_id"), rec.get("runtime_arn")
    fn, gw_role, fn_role = rec.get("function"), rec.get("gateway_role"), rec.get("function_role")
    plan = {"name": name, "gateway": None, "targets": [], "function": None, "roles": [], "client": None,
            "pool": None, "log_group": None}

    gw = None
    if gid:
        try:
            gw = ctl.get_gateway(gatewayIdentifier=gid)
        except ClientError as e:
            if not _missing(e):
                raise
    if gw:
        if not gateway_is_ours(gw):
            raise Stop(f"gateway {gid} does not carry this project's tags. Not deleting anything.")
        if gw["name"] != name:
            raise Stop(f"gateway {gid} is named {gw['name']}, the record says {name}. Not deleting anything.")
        role = gw["roleArn"].rsplit("/", 1)[-1]
        fns = [i["interceptor"]["lambda"]["arn"].split(":")[6] for i in gw.get("interceptorConfigurations") or []]
        jwt_cfg = (gw.get("authorizerConfiguration") or {}).get("customJWTAuthorizer") or {}
        clients = jwt_cfg.get("allowedClients") or []
        gw_pool = jwt_cfg.get("discoveryUrl", "").split("/")[3] if jwt_cfg.get("discoveryUrl") else None
        for label, recorded, live in (("role", gw_role, [role]), ("interceptor", fn, fns),
                                      ("app client", client, clients), ("user pool", pool, [gw_pool])):
            if recorded and live != [recorded]:
                raise Stop(f"gateway {gid} uses {label} {live}, the record says {recorded}. Not deleting anything.")
        gw_role, fn = gw_role or role, fn or (fns[0] if len(fns) == 1 else None)
        client, pool = client or (clients[0] if len(clients) == 1 else None), pool or gw_pool
        for t in ctl.list_gateway_targets(gatewayIdentifier=gid).get("items", []):
            cfg = ctl.get_gateway_target(gatewayIdentifier=gid, targetId=t["targetId"])["targetConfiguration"]
            endpoint = ((cfg.get("inference") or {}).get("provider") or {}).get("endpoint", "")
            if runtime and not endpoint.endswith("/runtimes/" + quote(runtime, safe="")):
                raise Stop(f"gateway {gid} target {t['name']} does not point at the recorded router Runtime "
                           f"{runtime}. Not deleting anything.")
            plan["targets"].append(t["targetId"])
        plan["gateway"] = gid

    if fn:
        try:
            arn = lam.get_function(FunctionName=fn)["Configuration"]["FunctionArn"]
            if not function_is_ours(arn):
                raise Stop(f"Lambda {fn} does not carry this project's tags. Not deleting anything.")
            plan["function"] = fn
        except ClientError as e:
            if not _missing(e):
                raise
        if not KEEP_LOGS:
            lg = f"/aws/lambda/{fn}"
            if any(g["logGroupName"] == lg for g in
                   logs.describe_log_groups(logGroupNamePrefix=lg).get("logGroups", [])):
                plan["log_group"] = lg
    for r in dict.fromkeys(x for x in (gw_role, fn_role) if x):
        try:
            if not role_is_ours(r):
                raise Stop(f"IAM role {r} does not carry this project's tags. Not deleting anything.")
            plan["roles"].append(r)
        except ClientError as e:
            if not _missing(e):
                raise
    if client and pool:
        try:
            c = cog.describe_user_pool_client(UserPoolId=pool, ClientId=client)["UserPoolClient"]
            if c["ClientName"] != f"{name}-api":
                raise Stop(f"app client {client} is named {c['ClientName']}, expected {name}-api. Not deleting anything.")
            plan["client"], plan["pool"] = client, pool
        except ClientError as e:
            if not _missing(e):
                raise
    return plan


def show(plan: dict):
    if not plan:
        info(f"none recorded ({os.path.relpath(RECORD, ROOT)} not found, no GATEWAY_ID)")
        return
    info(f"gateway      {plan['gateway'] or 'already gone'}"
         + (f" ({len(plan['targets'])} target(s); name, tags, role, interceptor, client and router verified)"
            if plan["gateway"] else ""))
    info(f"interceptor  {plan['function'] or 'already gone'}")
    info(f"IAM roles    {', '.join(plan['roles']) or 'already gone'}")
    info(f"app client   {plan['client'] + ' in ' + plan['pool'] + ' (the pool, the UI client and users are kept)' if plan['client'] else 'already gone'}")
    info(f"log group    {plan['log_group'] or ('kept (KEEP_LOGS=1)' if KEEP_LOGS else 'none')}")


def plan_cmd():
    show(resolve())


def down():
    plan = resolve()
    if not plan:
        info(f"No gateway recorded ({os.path.relpath(RECORD, ROOT)} not found, no GATEWAY_ID): nothing deleted.")
        return
    show(plan)
    gid = plan["gateway"]
    if gid:
        step(f"Gateway {gid} and its targets")
        for tid in plan["targets"]:
            ctl.delete_gateway_target(gatewayIdentifier=gid, targetId=tid)
        for _ in range(60):
            if not ctl.list_gateway_targets(gatewayIdentifier=gid).get("items"):
                break
            time.sleep(5)
        ctl.delete_gateway(gatewayIdentifier=gid)
    if plan["function"]:
        step(f"Lambda {plan['function']}")
        lam.delete_function(FunctionName=plan["function"])
    for r in plan["roles"]:
        step(f"IAM role {r}")
        for pn in iam.list_role_policies(RoleName=r)["PolicyNames"]:
            iam.delete_role_policy(RoleName=r, PolicyName=pn)
        iam.delete_role(RoleName=r)
    if plan["client"]:
        step(f"Cognito app client {plan['client']} (the pool, the UI client and users are untouched)")
        cog.delete_user_pool_client(UserPoolId=plan["pool"], ClientId=plan["client"])
    if plan["log_group"]:
        step(f"Log group {plan['log_group']}")
        try:
            logs.delete_log_group(logGroupName=plan["log_group"])
        except logs.exceptions.ResourceNotFoundException:
            pass
    if os.path.exists(RECORD):
        os.remove(RECORD)
    step("Done")


def _require(*names):
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} (scripts/deploy_gateway.sh does this).")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if cmd in ("up", "status"):
            _require("COGNITO_USER_POOL_ID", "AGENT_RUNTIME_ARN")
        {"up": up, "status": status, "plan": plan_cmd, "down": down}.get(cmd, lambda: print(__doc__))()
    except ClientError as e:
        raise SystemExit(f"AWS error: {e.response['Error']['Code']}: {e.response['Error']['Message']}")
