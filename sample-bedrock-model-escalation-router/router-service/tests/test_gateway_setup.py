"""Tests for the E16 gateway teardown (scripts/gateway_setup.py plan / down, used by
scripts/destroy_all.sh): only recorded resources are deleted, each is checked first, and any
mismatch stops before the first deletion. AWS clients are mocked — no AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock
from urllib.parse import quote

from botocore.exceptions import ClientError

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "..", "scripts", "gateway_setup.py")
ACCOUNT, REGION = "111122223333", "us-west-2"
RUNTIME = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/router-ABC"
POOL, CLIENT_ID, GID = "us-west-2_POOL", "client123", "router-gw-abc"
TAGS = {"Project": "model-router", "Component": "model-api-gateway"}


def load():
    sts = mock.MagicMock()
    sts.get_caller_identity.return_value = {"Account": ACCOUNT}
    session = mock.MagicMock()
    session.client.side_effect = lambda name: sts if name == "sts" else mock.MagicMock()
    with mock.patch.dict(os.environ, {"AWS_REGION": REGION}), mock.patch("boto3.Session", return_value=session):
        spec = importlib.util.spec_from_file_location("gateway_setup_under_test", PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def missing():
    return ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}}, "Get")


def record(**over):
    rec = {"account": ACCOUNT, "region": REGION, "name": "router-gw", "client_id": CLIENT_ID, "pool_id": POOL,
           "function_role": "router-gw-interceptor-role", "function": "router-gw-interceptor",
           "gateway_role": "router-gw-role", "gateway_id": GID, "target_id": "T1", "runtime_arn": RUNTIME}
    rec.update(over)
    return rec


class Env:
    """A deployed endpoint as AWS would report it; tweak fields to create mismatches."""

    def __init__(self, mod, rec=None, gw_tags=TAGS, fn_tags=TAGS, role_tags=TAGS, endpoint_runtime=RUNTIME,
                 gw_role="router-gw-role", client_name="router-gw-api", gone=()):
        self.mod, self.dir = mod, tempfile.TemporaryDirectory(dir=HERE)
        mod.RECORD = os.path.join(self.dir.name, ".deployed.json")
        if rec is not None:
            with open(mod.RECORD, "w") as f:
                json.dump(rec, f)
        mod.ctl, mod.lam, mod.iam, mod.cog, mod.logs = (mock.MagicMock() for _ in range(5))
        fn_arn = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:router-gw-interceptor"
        if "gateway" in gone:
            mod.ctl.get_gateway.side_effect = missing()
        else:
            mod.ctl.get_gateway.return_value = {
                "gatewayId": GID, "name": "router-gw", "gatewayArn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{GID}",
                "roleArn": f"arn:aws:iam::{ACCOUNT}:role/{gw_role}",
                "interceptorConfigurations": [{"interceptor": {"lambda": {"arn": fn_arn}}}],
                "authorizerConfiguration": {"customJWTAuthorizer": {
                    "discoveryUrl": f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}/.well-known/openid-configuration",
                    "allowedClients": [CLIENT_ID]}}}
        mod.ctl.list_tags_for_resource.return_value = {"tags": gw_tags}
        mod.ctl.list_gateway_targets.side_effect = [{"items": [{"targetId": "T1", "name": "router"}]}, {"items": []}]
        mod.ctl.get_gateway_target.return_value = {"targetConfiguration": {"inference": {"provider": {
            "endpoint": f"https://bedrock-agentcore.{REGION}.amazonaws.com/runtimes/{quote(endpoint_runtime, safe='')}"}}}}
        if "function" in gone:
            mod.lam.get_function.side_effect = missing()
        else:
            mod.lam.get_function.return_value = {"Configuration": {"FunctionArn": fn_arn}}
        mod.lam.list_tags.return_value = {"Tags": fn_tags}
        if "roles" in gone:
            mod.iam.list_role_tags.side_effect = ClientError({"Error": {"Code": "NoSuchEntity", "Message": "x"}}, "L")
        else:
            mod.iam.list_role_tags.return_value = {"Tags": [{"Key": k, "Value": v} for k, v in role_tags.items()]}
        mod.iam.list_role_policies.return_value = {"PolicyNames": ["p"]}
        if "client" in gone:
            mod.cog.describe_user_pool_client.side_effect = missing()
        else:
            mod.cog.describe_user_pool_client.return_value = {"UserPoolClient": {"ClientName": client_name}}
        mod.logs.describe_log_groups.return_value = {"logGroups": [{"logGroupName": "/aws/lambda/router-gw-interceptor"}]}

    def deletes(self):
        m = self.mod
        return [c for c in (m.ctl.delete_gateway_target, m.ctl.delete_gateway, m.lam.delete_function,
                            m.iam.delete_role, m.iam.delete_role_policy, m.cog.delete_user_pool_client,
                            m.logs.delete_log_group) if c.called]

    def close(self):
        self.dir.cleanup()


class TeardownTests(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.envs = []
        self.mod.KEEP_LOGS = False
        os.environ.pop("GATEWAY_ID", None)

    def tearDown(self):
        for e in self.envs:
            e.close()

    def env(self, **kw):
        e = Env(self.mod, **kw)
        self.envs.append(e)
        return e

    def test_nothing_recorded_deletes_nothing(self):
        e = self.env(rec=None)
        self.assertEqual(self.mod.resolve(), {})
        self.mod.down()
        self.assertEqual(e.deletes(), [])
        self.mod.ctl.list_gateways.assert_not_called()          # never a lookup by name

    def test_recorded_resources_are_verified_then_deleted_in_order(self):
        e = self.env(rec=record())
        calls = mock.MagicMock()
        for name, fn in (("target", self.mod.ctl.delete_gateway_target), ("gateway", self.mod.ctl.delete_gateway),
                         ("function", self.mod.lam.delete_function), ("role", self.mod.iam.delete_role),
                         ("client", self.mod.cog.delete_user_pool_client), ("logs", self.mod.logs.delete_log_group)):
            fn.side_effect = lambda *a, _n=name, **k: calls(_n, k)
        with mock.patch.object(self.mod.time, "sleep"):
            self.mod.down()
        order = [c.args[0] for c in calls.call_args_list]
        self.assertEqual(order, ["target", "gateway", "function", "role", "role", "client", "logs"])
        self.mod.cog.delete_user_pool_client.assert_called_once_with(UserPoolId=POOL, ClientId=CLIENT_ID)
        deleted_roles = [c.kwargs["RoleName"] for c in self.mod.iam.delete_role.call_args_list]
        self.assertEqual(sorted(deleted_roles), ["router-gw-interceptor-role", "router-gw-role"])
        self.assertFalse(os.path.exists(self.mod.RECORD))       # record removed once everything is gone

    def test_any_mismatch_stops_before_the_first_deletion(self):
        cases = {
            "gateway without project tags": dict(gw_tags={}),
            "target points at another Runtime": dict(endpoint_runtime=RUNTIME.replace("router-ABC", "other")),
            "gateway uses another role": dict(gw_role="someone-elses-role"),
            "Lambda without project tags": dict(fn_tags={"Project": "other"}),
            "role without project tags": dict(role_tags={}),
            "app client renamed": dict(client_name="RouterHostedUi-ui"),
        }
        for name, kw in cases.items():
            with self.subTest(name):
                e = self.env(rec=record(), **kw)
                with self.assertRaises(self.mod.Stop):
                    self.mod.down()
                self.assertEqual(e.deletes(), [])
                self.assertTrue(os.path.exists(self.mod.RECORD))  # kept for a re-run

    def test_record_for_another_account_or_region_is_refused(self):
        for over in ({"account": "999999999999"}, {"region": "eu-west-1"}):
            with self.subTest(over):
                e = self.env(rec=record(**over))
                with self.assertRaises(self.mod.Stop):
                    self.mod.down()
                self.assertEqual(e.deletes(), [])

    def test_already_gone_is_skipped_and_rerun_is_safe(self):
        e = self.env(rec=record(), gone=("gateway", "function", "roles", "client"))
        self.mod.logs.describe_log_groups.return_value = {"logGroups": []}
        self.mod.down()
        self.assertEqual(e.deletes(), [])
        self.assertFalse(os.path.exists(self.mod.RECORD))

    def test_keep_logs(self):
        self.env(rec=record())
        self.mod.KEEP_LOGS = True
        with mock.patch.object(self.mod.time, "sleep"):
            self.mod.down()
        self.mod.logs.delete_log_group.assert_not_called()
        self.mod.lam.delete_function.assert_called_once()

    def test_explicit_gateway_id_without_record(self):
        self.env(rec=None)
        with mock.patch.dict(os.environ, {"GATEWAY_ID": GID}):
            plan = self.mod.resolve()
        # Everything else comes from the gateway itself (and is still checked).
        self.assertEqual((plan["gateway"], plan["function"], plan["client"], plan["pool"]),
                         (GID, "router-gw-interceptor", CLIENT_ID, POOL))
        self.assertEqual(plan["roles"], ["router-gw-role"])

    def test_plan_deletes_nothing(self):
        e = self.env(rec=record())
        self.mod.plan_cmd()
        self.assertEqual(e.deletes(), [])


class AdoptionTests(unittest.TestCase):
    """`up` without a record adopts a same-named resource only if it carries the project tags."""

    def setUp(self):
        self.mod = load()
        self.e = Env(self.mod, rec=None)

    def tearDown(self):
        self.e.close()

    def test_untagged_same_name_gateway_is_not_adopted(self):
        self.mod.ctl.get_paginator.return_value.paginate.return_value = [{"items": [{"name": "router-gw",
                                                                                     "gatewayId": "foreign"}]}]
        self.mod.ctl.list_tags_for_resource.return_value = {"tags": {}}
        with self.assertRaises(self.mod.Stop):
            self.mod.find_gateway()

    def test_tagged_same_name_gateway_is_adopted(self):
        self.mod.ctl.get_paginator.return_value.paginate.return_value = [{"items": [{"name": "router-gw",
                                                                                     "gatewayId": GID}]}]
        self.assertEqual(self.mod.find_gateway()["gatewayId"], GID)

    def test_recorded_gateway_is_used_without_a_name_lookup(self):
        with open(self.mod.RECORD, "w") as f:
            json.dump(record(), f)
        self.assertEqual(self.mod.find_gateway()["gatewayId"], GID)
        self.mod.ctl.get_paginator.assert_not_called()

    def test_untagged_same_name_role_is_not_adopted(self):
        self.mod.iam.exceptions.EntityAlreadyExistsException = type("Exists", (Exception,), {})
        self.mod.iam.create_role.side_effect = self.mod.iam.exceptions.EntityAlreadyExistsException()
        self.mod.iam.list_role_tags.return_value = {"Tags": []}
        with self.assertRaises(self.mod.Stop):
            self.mod.ensure_role("router-gw-role", "bedrock-agentcore.amazonaws.com", {})
        self.mod.iam.put_role_policy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
