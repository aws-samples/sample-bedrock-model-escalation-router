"""Local dev server that mimics the Lambda Function URLs for testing."""

import sys
import os
import json
import importlib.util

from flask import Flask, request

os.environ.setdefault("REQUESTS_TABLE", "EscalationRouterRequests")
os.environ.setdefault("WORKFLOWS_TABLE", "EscalationRouterWorkflows")

BASE = os.path.dirname(__file__)


def load_lambda(name, folder):
    sys.path.insert(0, os.path.join(BASE, "lambda", folder))
    spec = importlib.util.spec_from_file_location(name, os.path.join(BASE, "lambda", folder, "app.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


router_mod = load_lambda("router_app", "router")
workflow_mod = load_lambda("workflow_app", "workflow")

app = Flask(__name__)


@app.route("/router", methods=["POST"])
def router():
    event = {"body": json.dumps(request.json)}
    result = router_mod.handler(event, None)
    return json.loads(result["body"]), result["statusCode"]


@app.route("/workflow", methods=["POST"])
def workflow():
    event = {"body": json.dumps(request.json)}
    result = workflow_mod.handler(event, None)
    return json.loads(result["body"]), result["statusCode"]


if __name__ == "__main__":
    print("Local server running:")
    print("  Router:   http://localhost:5000/router")
    print("  Workflow: http://localhost:5000/workflow")
    app.run(port=5000, debug=False)
