"""Tests for the E16 gateway REQUEST interceptor: token verification, the group rule, identity and
session headers, the router's request check, and fail-closed behavior. Keys are generated
locally — no AWS or network calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import base64
import importlib.util
import json
import os
import sys
import time
import unittest
from unittest import mock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

PATH = os.path.join(os.path.dirname(__file__), "..", "gateway", "interceptor", "lambda_function.py")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))   # bundled modules (as in the zip)
os.environ.setdefault("AWS_REGION", "us-west-2")

import model_api_request  # noqa: E402
ISSUER = "https://cognito-idp.us-west-2.amazonaws.com/us-west-2_TEST"
CLIENT = "client-abc"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def load(**env):
    base = {"OIDC_DISCOVERY_URL": ISSUER + "/.well-known/openid-configuration", "ALLOWED_CLIENTS": CLIENT}
    base.update(env)
    with mock.patch.dict(os.environ, {k: v for k, v in base.items() if v is not None}, clear=False):
        for k, v in base.items():
            if v is None:
                os.environ.pop(k, None)
        spec = importlib.util.spec_from_file_location("interceptor_under_test", PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

    class Jwks:
        def get_signing_key_from_jwt(self, token):
            return type("K", (), {"key": KEY.public_key()})()
    mod._provider.update(issuer=ISSUER, jwks=Jwks())   # discovery result, without the network
    return mod


def token(key=KEY, alg="RS256", **claims):
    now = int(time.time())
    body = {"iss": ISSUER, "sub": "user-123", "client_id": CLIENT, "token_use": "access",
            "iat": now, "exp": now + 600, **claims}
    body = {k: v for k, v in body.items() if v is not None}
    return jwt.encode(body, key, algorithm=alg)


def b64(obj) -> str:
    return base64.b64encode((obj if isinstance(obj, str) else json.dumps(obj)).encode()).decode()


VALID = b64({"model": "router", "messages": [{"role": "user", "content": "hi"}]})


def event(auth=None, extra_headers=None, body=VALID):
    headers = {"Content-Type": "application/json", **(extra_headers or {})}
    if auth is not None:
        headers["Authorization"] = auth
    return {"interceptorInputVersion": "1.0",
            "http": {"gatewayRequest": {"path": "/router/v1/chat/completions", "httpMethod": "POST",
                                        "headers": headers, "body": body}}}


def status_of(out):
    resp = out["http"].get("transformedGatewayResponse")
    return resp["statusCode"] if resp else 200


class AllowedTests(unittest.TestCase):
    def test_valid_token_sets_identity_and_session_and_passes_body(self):
        mod = load()
        out = mod.lambda_handler(event("Bearer " + token()), None)
        req = out["http"]["transformedGatewayRequest"]
        self.assertEqual(out["interceptorOutputVersion"], "1.0")
        self.assertEqual(req["headers"][mod.USER_HEADER], "user-123")
        self.assertTrue(req["headers"][mod.SESSION_HEADER].startswith("router-user-"))
        self.assertGreaterEqual(len(req["headers"][mod.SESSION_HEADER]), 33)
        self.assertEqual(req["body"], VALID)                                  # unchanged
        self.assertNotIn("transformedGatewayResponse", out["http"])

    def test_client_sent_identity_and_session_are_replaced(self):
        mod = load()
        forged = {mod.USER_HEADER: "someone-else", mod.SESSION_HEADER: "x" * 40}
        req = mod.lambda_handler(event("Bearer " + token(), forged), None)["http"]["transformedGatewayRequest"]
        self.assertEqual(req["headers"][mod.USER_HEADER], "user-123")
        self.assertNotEqual(req["headers"][mod.SESSION_HEADER], "x" * 40)

    def test_session_is_stable_per_user_and_distinct_across_users(self):
        mod = load()
        self.assertEqual(mod.session_id(ISSUER, "a"), mod.session_id(ISSUER, "a"))
        self.assertNotEqual(mod.session_id(ISSUER, "a"), mod.session_id(ISSUER, "b"))

    def test_required_group_member_is_allowed(self):
        mod = load(REQUIRED_GROUP="router-users")
        self.assertEqual(status_of(mod.lambda_handler(
            event("Bearer " + token(**{"cognito:groups": ["router-users"]})), None)), 200)

    def test_audience_mode(self):
        mod = load(ALLOWED_CLIENTS="", ALLOWED_AUDIENCE="api://router")
        self.assertEqual(status_of(mod.lambda_handler(event("Bearer " + token(aud="api://router")), None)), 200)
        self.assertEqual(status_of(mod.lambda_handler(event("Bearer " + token(aud="api://other")), None)), 401)
        self.assertEqual(status_of(mod.lambda_handler(event("Bearer " + token()), None)), 401)   # no aud


def assert_refused(test, mod, ev, status):
    out = mod.lambda_handler(ev, None)
    test.assertNotIn("transformedGatewayRequest", out["http"])       # never reaches the router
    resp = out["http"]["transformedGatewayResponse"]
    test.assertEqual(resp["statusCode"], status)
    test.assertEqual(resp["contentType"], "application/json")
    body = json.loads(base64.b64decode(resp["body"]))
    test.assertIn("error", body)
    return body["error"]


class RefusedTests(unittest.TestCase):
    def assertRefused(self, mod, ev, status):
        return assert_refused(self, mod, ev, status)

    def test_token_problems_are_401(self):
        mod = load()
        now = int(time.time())
        cases = {
            "no header": event(None),
            "not bearer": event("Basic abc"),
            "empty bearer": event("Bearer "),
            "garbage": event("Bearer not.a.jwt"),
            "expired": event("Bearer " + token(exp=now - 10)),
            "wrong signer": event("Bearer " + token(key=OTHER_KEY)),
            "wrong issuer": event("Bearer " + token(iss="https://evil.example.com")),
            "other client": event("Bearer " + token(client_id="other-client")),
            "id token": event("Bearer " + token(token_use="id")),
            "no sub": event("Bearer " + token(sub=None)),
            "unsigned": event("Bearer " + jwt.encode({"iss": ISSUER, "sub": "u", "client_id": CLIENT,
                                                     "iat": now, "exp": now + 60}, None, algorithm="none")),
            "HS256 with public key": event("Bearer " + token(key="secret-not-the-provider-key", alg="HS256")),
        }
        for name, ev in cases.items():
            with self.subTest(name):
                self.assertRefused(mod, ev, 401)

    def test_not_in_required_group_is_403(self):
        mod = load(REQUIRED_GROUP="router-users")
        self.assertRefused(mod, event("Bearer " + token(**{"cognito:groups": ["others"]})), 403)
        self.assertRefused(mod, event("Bearer " + token()), 403)

    def test_unconfigured_denies_everything(self):
        for env in ({"OIDC_DISCOVERY_URL": None}, {"OIDC_DISCOVERY_URL": "http://insecure/.well-known/x"},
                    {"ALLOWED_CLIENTS": None}):
            with self.subTest(env):
                self.assertRefused(load(**env), event("Bearer " + token()), 403)

    def test_identity_provider_unreachable_fails_closed_and_retries(self):
        mod = load()
        mod._provider.clear()
        with mock.patch.object(mod.urllib.request, "urlopen", side_effect=OSError("down")):
            self.assertRefused(mod, event("Bearer " + token()), 401)
        self.assertEqual(mod._provider, {})            # nothing cached → the next request retries

    def test_unexpected_error_fails_closed(self):
        mod = load()
        with mock.patch.object(mod, "verify", side_effect=RuntimeError("boom")):
            self.assertRefused(mod, event("Bearer " + token()), 401)

    def test_no_token_or_claims_in_logs(self):
        mod = load()
        tok = token()
        with self.assertLogs(mod.log, level="INFO") as logs:
            mod.lambda_handler(event("Bearer " + tok), None)
            mod.lambda_handler(event("Bearer " + token(client_id="x")), None)
        text = "\n".join(logs.output)
        self.assertNotIn(tok, text)
        self.assertNotIn("user-123", text)


class RequestCheckTests(unittest.TestCase):
    """The router's own request check, answered by the interceptor with the standard error and
    status (the Runtime would replace a router 4xx with its own 424)."""

    def refused(self, body, status, **env):
        return assert_refused(self, load(**env), event("Bearer " + token(), body=body), status)

    def test_same_errors_as_the_router(self):
        msgs = [{"role": "user", "content": "hi"}]
        cases = [
            ({"model": "router", "messages": msgs, "seed": 7}, 400, "unsupported_parameter"),
            ({"model": "gpt-4", "messages": msgs}, 404, "model_not_found"),
            ({"messages": msgs}, 400, None),
            ({"model": "router", "messages": []}, 400, None),
            ({"model": "router", "messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
             400, "unsupported_content"),
        ]
        for payload, status, code in cases:
            with self.subTest(payload):
                err = self.refused(b64(payload), status)
                with self.assertRaises(model_api_request.ApiError) as cm:   # identical to the router's
                    model_api_request.parse_request(payload)
                self.assertEqual(err, cm.exception.body()["error"])
                self.assertEqual(err["code"], code)

    def test_ui_prompt_payload_never_reaches_the_router(self):
        # The hosted UI's payload carries its own user and session; a gateway caller must not use it.
        for payload in ({"model": "router", "prompt": "hi", "actor_id": "someone-else", "session_id": "s" * 40},
                        {"model": "router", "messages": [{"role": "user", "content": "hi"}], "prompt": "hi"},
                        {"model": "router", "messages": [{"role": "user", "content": "hi"}],
                         "actor_id": "someone-else"}):
            with self.subTest(payload):
                self.assertEqual(self.refused(b64(payload), 400)["code"], "unsupported_parameter")

    def test_body_must_be_a_json_object(self):
        for body in (None, "", "not base64!!", b64("not json"), b64([1, 2]), b64("null")):
            with self.subTest(body):
                self.assertEqual(self.refused(body, 400)["code"], "invalid_json")

    def test_request_over_the_size_limit(self):
        with mock.patch.object(model_api_request, "context_limit", return_value=10):
            err = self.refused(b64({"model": "router", "messages": [{"role": "user", "content": "x" * 300}]}), 400)
        self.assertEqual(err["code"], "context_length_exceeded")

    def test_size_limit_follows_the_router_tier_settings(self):
        # The interceptor gets the Runtime's TIER_n_MODEL / MAX_ESCALATION_TIER (copied at deploy);
        # the limit is computed by the router's code from them.
        import config
        tiers = config.build_tiers({1: "us.amazon.nova-micro-v1:0"})
        with mock.patch.object(model_api_request, "MODEL_TIERS", tiers), \
                mock.patch.object(model_api_request, "MAX_ESCALATION_TIER", 3):
            self.assertEqual(model_api_request.context_limit(), 128_000 - 10_240)

    def test_token_is_checked_before_the_body(self):
        mod = load()
        bad = b64({"model": "gpt-4", "messages": []})
        assert_refused(self, mod, event("Bearer not.a.jwt", body=bad), 401)
        assert_refused(self, mod, event(None, body="garbage"), 401)

    def test_check_failure_fails_closed(self):
        mod = load()
        with mock.patch.object(mod.model_api_request, "parse_request", side_effect=RuntimeError("boom")):
            self.assertEqual(assert_refused(self, mod, event("Bearer " + token()), 500)["code"], "server_error")

    def test_rejection_logs_no_request_text(self):
        mod = load()
        secret = "confidential-prompt-text"
        with self.assertLogs(mod.log, level="INFO") as logs:
            mod.lambda_handler(event("Bearer " + token(), body=b64(
                {"model": "router", "messages": [{"role": "user", "content": secret}], "seed": 1})), None)
        self.assertNotIn(secret, "\n".join(logs.output))
        self.assertIn("rejected status=400 reason=unsupported_parameter", "\n".join(logs.output))


class EmailLabelTests(unittest.TestCase):
    """E17: the email header (request labels only) — always set, never trusted from the client,
    never a reason to refuse."""
    POOL = ISSUER.rsplit("/", 1)[-1]

    def allowed_headers(self, mod, tok, extra=None):
        out = mod.lambda_handler(event("Bearer " + tok, extra), None)
        return out["http"]["transformedGatewayRequest"]["headers"]

    def cognito(self, mod, email="a@example.com", sub="user-123", error=None):
        client = mock.MagicMock()
        if error:
            client.admin_get_user.side_effect = error
        else:
            client.admin_get_user.return_value = {"UserAttributes": [{"Name": "sub", "Value": sub},
                                                                     {"Name": "email", "Value": email}]}
        mod._cognito[:] = [client]
        return client

    def test_looked_up_by_the_verified_identity_and_cached(self):
        mod = load(USER_POOL_ID=self.POOL)
        client = self.cognito(mod)
        tok = token(username="user-123")
        self.assertEqual(self.allowed_headers(mod, tok)[mod.EMAIL_HEADER], "a@example.com")
        self.allowed_headers(mod, tok)
        client.admin_get_user.assert_called_once_with(UserPoolId=self.POOL, Username="user-123")   # cached

    def test_from_the_token_when_it_carries_one(self):
        mod = load(USER_POOL_ID=self.POOL)
        client = self.cognito(mod)
        self.assertEqual(self.allowed_headers(mod, token(email="t@example.com"))[mod.EMAIL_HEADER], "t@example.com")
        client.admin_get_user.assert_not_called()

    def test_client_copy_is_always_replaced(self):
        mod = load(USER_POOL_ID=self.POOL)
        self.cognito(mod, error=RuntimeError("throttled"))
        h = self.allowed_headers(mod, token(), {"X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserEmail": "ceo@example.com"})
        self.assertEqual(h[mod.EMAIL_HEADER], "")

    def test_lookup_problems_never_refuse_the_request(self):
        cases = {"lookup fails": dict(error=RuntimeError("down")), "another user's record": dict(sub="someone-else")}
        for name, kw in cases.items():
            with self.subTest(name):
                mod = load(USER_POOL_ID=self.POOL)
                self.cognito(mod, **kw)
                h = self.allowed_headers(mod, token())
                self.assertEqual((h[mod.USER_HEADER], h[mod.EMAIL_HEADER]), ("user-123", ""))

    def test_no_lookup_without_a_pool_or_for_another_issuer(self):
        for env in ({}, {"USER_POOL_ID": "us-west-2_OTHER"}):
            with self.subTest(env):
                mod = load(**env)
                client = self.cognito(mod)
                self.assertEqual(self.allowed_headers(mod, token())[mod.EMAIL_HEADER], "")
                client.admin_get_user.assert_not_called()

    def test_email_is_never_logged(self):
        mod = load(USER_POOL_ID=self.POOL)
        self.cognito(mod, email="secret.person@example.com")
        with self.assertLogs(mod.log, level="INFO") as logs:
            self.allowed_headers(mod, token())
        self.assertNotIn("secret.person", "\n".join(logs.output))


class ModelListTests(unittest.TestCase):
    def ev(self, auth, method="GET", path="/inference/v1/models"):
        e = event(auth, body=None)
        e["http"]["gatewayRequest"].update(httpMethod=method, path=path)
        return e

    def test_signed_in_clients_can_list_the_router_model(self):
        mod = load()
        out = mod.lambda_handler(self.ev("Bearer " + token()), None)
        resp = out["http"]["transformedGatewayResponse"]
        self.assertEqual(resp["statusCode"], 200)
        self.assertEqual([m["id"] for m in json.loads(base64.b64decode(resp["body"]))["data"]], ["router"])

    def test_as_the_gateway_forwards_it(self):   # POST, without the /inference prefix (live)
        out = load().lambda_handler(self.ev("Bearer " + token(), "POST", "/v1/models"), None)
        self.assertEqual(out["http"]["transformedGatewayResponse"]["statusCode"], 200)

    def test_listing_still_requires_a_valid_token(self):
        assert_refused(self, load(), self.ev(None), 401)
        assert_refused(self, load(), self.ev("Bearer not.a.jwt"), 401)

    def test_decisions_name_the_endpoint_not_the_content(self):
        mod = load()
        with self.assertLogs(mod.log, level="INFO") as logs:
            mod.lambda_handler(self.ev("Bearer " + token(), "POST", "/inference/v1/chat/completions?x=secret"), None)
        text = "\n".join(logs.output)
        self.assertIn("at=POST /inference/v1/chat/completions", text)
        self.assertNotIn("secret", text)


if __name__ == "__main__":
    unittest.main()
