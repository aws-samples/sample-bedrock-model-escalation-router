"""E10 — routing evaluation runner for the AgentCore Model Escalation Router.

Two measurements per turn (DESIGN.md §13 E10):
  - routing accuracy — did the router start on the expected tier? (deterministic, vs. the
    owner-approved labels in eval/cases/*.yaml)
  - answer quality   — AgentCore Evaluations, LLM-as-a-Judge, built-in evaluators
    (batch evaluation over the run's sessions; no ground truth)

Commands (run from router-service/):
  .venv/bin/python eval/run_eval.py run   [--runs N] [--only ID,ID] [--region R]
      Sends every case to the deployed Runtime and writes eval/results/<run-id>/
      (results.json + report.md with routing accuracy, cost, estimated savings).
  .venv/bin/python eval/run_eval.py run --gateway [--token-file .api-token] [--only ID,ID]
      The same cases through the model endpoint (E16: AgentCore Gateway, OpenAI Chat
      Completions) as a standard client sends them: each turn carries the earlier turns as
      messages. Compare with a Runtime run: report <gateway-run-id> --compare <runtime-run-id>.
      Text only, so cases with attachments are skipped. Routing and cost only (no quality score).
  .venv/bin/python eval/run_eval.py score <run-id> [--region R]
      A few minutes after `run` (traces need time to reach CloudWatch): starts an AgentCore
      batch evaluation of the run's sessions, waits, and adds quality scores to the report.
  .venv/bin/python eval/run_eval.py report <run-id> [--compare <older-run-id>]
      Rebuilds report.md, optionally with a per-turn diff against an earlier run.

  .venv/bin/python eval/run_eval.py agent [--only ag-01,ag-06] [--token-file .api-token]
      E18: coding-agent tasks with tools through the model endpoint (eval/agent/; see agent_eval.py).

Each run makes real Bedrock calls and writes eval sessions to Memory (actor eval-<run-id>).
Only synthetic prompts and documents are used.
"""

from __future__ import annotations

import argparse
import base64
import collections
import datetime as dt
import glob
import html
import json
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid

import boto3
import yaml
from botocore.config import Config

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
CASES_DIR = os.path.join(HERE, "cases")
FIXTURES_DIR = os.path.join(HERE, "fixtures")
RESULTS_DIR = os.path.join(HERE, "results")
EVALUATORS = ["Builtin.Correctness", "Builtin.Helpfulness"]
TRACE_DELAY_MIN = 5  # minutes after a run before its traces are reliably in CloudWatch


# --- cases --------------------------------------------------------------------
def load_cases(only: set = None) -> list:
    cases = []
    for path in sorted(glob.glob(os.path.join(CASES_DIR, "*.yaml"))):
        for c in yaml.safe_load(open(path)) or []:
            if not only or c["id"] in only:
                cases.append(c)
    return cases


def attachment_payload(names: list) -> list:
    out = []
    for n in names or []:
        with open(os.path.join(FIXTURES_DIR, n), "rb") as f:
            out.append({"name": n, "data_b64": base64.b64encode(f.read()).decode()})
    return out


# --- routing verdict (pure) ---------------------------------------------------
def start_tier(meta: dict):
    """Tier the router started on: escalation climbs one tier per extra model in the path."""
    if not meta or meta.get("final_tier") is None:
        return None
    return meta["final_tier"] - (len(meta.get("escalation_path") or [None]) - 1)


def routing_verdict(expected: int, acceptable, actual) -> str:
    """ok | under (started too low) | over (started too high) | error."""
    if actual is None:
        return "error"
    lo, hi = acceptable or (expected, expected)
    if actual < lo:
        return "under"
    if actual > hi:
        return "over"
    return "ok"


def parse_sse(lines) -> list:
    """AgentCore streaming response → event dicts (same format the UI reads)."""
    events = []
    for raw in lines:
        if not raw:
            continue
        line = raw.decode() if isinstance(raw, bytes) else raw
        if line.startswith("data:"):
            try:
                events.append(json.loads(line[5:].strip()))
            except ValueError:
                pass
    return events


# --- runtime ------------------------------------------------------------------
def runtime_arn(region: str) -> str:
    yml = os.path.join(ROOT, "agent", ".bedrock_agentcore.yaml")
    m = re.search(r"agent_id:\s*([A-Za-z0-9_-]+)", open(yml).read()) if os.path.exists(yml) else None
    if not m:
        sys.exit("No Runtime id in agent/.bedrock_agentcore.yaml — deploy the agent first.")
    ctl = boto3.client("bedrock-agentcore-control", region_name=region)
    return ctl.get_agent_runtime(agentRuntimeId=m.group(1))["agentRuntimeArn"], m.group(1)


def invoke(rt, arn: str, session_id: str, actor_id: str, turn: dict) -> list:
    body = {"prompt": turn["prompt"], "session_id": session_id, "actor_id": actor_id}
    if turn.get("attachments"):
        body["attachments"] = attachment_payload(turn["attachments"])
    resp = rt.invoke_agent_runtime(agentRuntimeArn=arn, runtimeSessionId=session_id,
                                   qualifier="DEFAULT", payload=json.dumps(body))
    return parse_sse(resp["response"].iter_lines())


def local_invoker(region: str, rt_id: str):
    """--local: call the router code in this working copy directly (nothing deployed), with the same
    Memory resource as the deployed Runtime so multi-turn cases behave the same. Routing and cost only —
    no traces are exported locally, so these runs cannot be quality-scored."""
    import contextlib
    import io
    env = boto3.client("bedrock-agentcore-control", region_name=region).get_agent_runtime(
        agentRuntimeId=rt_id).get("environmentVariables") or {}
    os.environ.update({k: v for k, v in env.items() if isinstance(v, str)})
    os.environ.setdefault("AWS_REGION", region)
    sys.path.insert(0, os.path.join(ROOT, "agent"))
    import agent  # noqa: E402  (imported after the environment is set)

    def call(session_id: str, actor_id: str, turn: dict) -> list:
        with contextlib.redirect_stdout(io.StringIO()):  # the agent's own log lines
            return list(agent.run_turn(turn["prompt"], session_id, actor_id,
                                       attachment_payload(turn.get("attachments")) or None))
    return call


class TokenRejected(Exception):
    """The model endpoint refused the API token (expired or invalid): stop the run, keep its rows."""


def gateway_invoker(region: str, token_file: str):
    """--gateway: send each turn to the model endpoint (E16) as a standard Chat Completions client
    does — the earlier turns as messages — and read routing from the response's x_router."""
    record = os.path.join(ROOT, "gateway", ".deployed.json")
    if not os.path.exists(record):
        sys.exit("No model endpoint recorded (gateway/.deployed.json) — run scripts/deploy_gateway.sh first.")
    if not os.path.exists(token_file):
        sys.exit(f"No API token at {token_file} — run scripts/get_api_token.py (see README).")
    gw = boto3.client("bedrock-agentcore-control", region_name=region).get_gateway(
        gatewayIdentifier=json.load(open(record))["gateway_id"])
    url = gw["gatewayUrl"].rstrip("/")
    endpoint = (url.split("/mcp")[0] if "/mcp" in url else url) + "/inference/v1/chat/completions"
    token = open(token_file).read().strip()

    def call(messages: list) -> list:
        req = urllib.request.Request(endpoint, method="POST", data=json.dumps(
            {"model": "router", "messages": messages}).encode(), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise TokenRejected()
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
        x = body.get("x_router") or {}
        return [{"type": "meta", "final_tier": x.get("tier"), "final_model": x.get("model"),
                 "escalation_path": x.get("escalation_path"), "score": x.get("score")},
                {"type": "token", "text": body["choices"][0]["message"]["content"]},
                {"type": "done", "cost": x.get("cost_usd"), "cost_if_top_tier": x.get("cost_if_top_tier_usd"),
                 "judge_scores": x.get("judge_scores"), "tokens": body.get("usage")}]
    return call, endpoint


def run_cases(args) -> None:
    gateway = getattr(args, "gateway", False)
    if args.local and gateway:
        sys.exit("--local and --gateway are separate modes; pick one.")
    mode = "local" if args.local else "gateway" if gateway else "runtime"
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S") + ("" if mode == "runtime" else f"-{mode}")
    arn, rt_id = runtime_arn(args.region)
    rt = boto3.client("bedrock-agentcore", region_name=args.region,
                      config=Config(read_timeout=600, retries={"max_attempts": 3}))
    local = local_invoker(args.region, rt_id) if args.local else None
    api = gateway_invoker(args.region, args.token_file)[0] if gateway else None
    cases = load_cases(set(args.only.split(",")) if args.only else None)
    skipped = []
    if gateway:   # the model endpoint is text only
        skipped = [c["id"] for c in cases if any(t.get("attachments") for t in c["turns"])]
        cases = [c for c in cases if c["id"] not in skipped]
        if skipped:
            print(f"Skipping {len(skipped)} case(s) with attachments (the model endpoint is text only): "
                  + ", ".join(skipped))
    actor = f"eval-{run_id}"
    started = dt.datetime.now(dt.timezone.utc)
    rows, sessions = [], []
    total_turns = sum(len(c["turns"]) for c in cases) * args.runs
    n = 0
    stopped = None
    for run in range(1, args.runs + 1):
        for c in cases:
            if stopped:
                break
            sid = str(uuid.uuid4())  # one session per case per run; runtimeSessionId needs >= 33 chars
            sessions.append({"session_id": sid, "case_id": c["id"], "run": run})
            messages = []   # --gateway: the conversation so far, as the client sends it
            for i, turn in enumerate(c["turns"], start=1):
                n += 1
                t0 = time.time()
                try:
                    if api:
                        messages.append({"role": "user", "content": turn["prompt"]})
                        events = api(messages)
                    else:
                        events = local(sid, actor, turn) if local else invoke(rt, arn, sid, actor, turn)
                    err = next((e.get("error") for e in events if e.get("type") == "error"), None)
                except TokenRejected:
                    stopped = (f"the API token was rejected at {c['id']} turn {i} (expired?); "
                               "get a new token and run the remaining cases with --only")
                    n -= 1
                    break
                except Exception as e:  # keep going: one failing case must not stop the run
                    events, err = [], f"invoke failed: {e}"
                meta = next((e for e in events if e.get("type") == "meta"), {})
                done = next((e for e in events if e.get("type") == "done"), {})
                actual = start_tier(meta)
                row = {
                    "run": run, "case_id": c["id"], "category": c["category"], "turn": i, "session_id": sid,
                    "expected_tier": turn["expected_tier"], "acceptable": turn.get("acceptable"),
                    "start_tier": actual, "final_tier": meta.get("final_tier"), "final_model": meta.get("final_model"),
                    "escalation_path": meta.get("escalation_path"), "score": meta.get("score"),
                    "ratings": meta.get("ratings"), "first_pass": meta.get("first_pass"),
                    "reclassified": meta.get("reclassified"),
                    "expected_doc_task": turn.get("expected_doc_task"), "doc_task": meta.get("doc_task"),
                    "cost": done.get("cost"), "cost_if_top_tier": done.get("cost_if_top_tier"),
                    "tokens": done.get("tokens"), "latency_s": round(time.time() - t0, 2), "trace_id": done.get("trace_id"),
                    "judge_scores": done.get("judge_scores"), "error": err,
                    "verdict": routing_verdict(turn["expected_tier"], turn.get("acceptable"), actual),
                    # For side-by-side review of behavior (synthetic cases and fixtures only).
                    "prompt": turn["prompt"], "doc_context": meta.get("doc_context"),
                    "answer": "".join(e.get("text", "") for e in events if e.get("type") == "token"),
                }
                rows.append(row)
                if api:
                    messages.append({"role": "assistant", "content": row["answer"]})
                print(f"[{n}/{total_turns}] {c['id']} t{i}: expected {turn['expected_tier']} "
                      f"started {actual} → {row['verdict']}" + (f"  ({err})" if err else ""))
    if stopped:
        print(f"\nStopped: {stopped}.")
    result = {"run_id": run_id, "mode": mode, "skipped_cases": skipped, "stopped": stopped,
              "region": args.region, "runtime_id": rt_id, "actor_id": actor,
              "started_at": started.isoformat(), "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
              "runs": args.runs, "sessions": sessions, "turns": rows, "quality": None}
    save(result)
    nxt = (f"compare: eval/run_eval.py report {run_id} --compare <runtime-run-id>" if mode == "gateway"
           else f"next, in ~5 minutes: eval/run_eval.py score {run_id}" if mode == "runtime" else "routing and cost only")
    print(f"\nRun {run_id} saved to eval/results/{run_id}/  ({nxt})")


# --- quality (AgentCore Evaluations, batch) ---------------------------------
def score_run(args) -> None:
    result = load(args.run_id)
    if result.get("mode") == "local":
        sys.exit("Local runs have no exported traces, so they cannot be quality-scored (routing and cost only).")
    if result.get("mode") == "gateway":
        sys.exit("Model-endpoint runs keep no per-case sessions to score (routing and cost only).")
    region = result["region"]
    # Traces take a few minutes to reach CloudWatch; scoring earlier finds no spans.
    ready = dt.datetime.fromisoformat(result["finished_at"]) + dt.timedelta(minutes=TRACE_DELAY_MIN)
    wait = (ready - dt.datetime.now(dt.timezone.utc)).total_seconds()
    if wait > 0:
        print(f"Waiting {int(wait)}s for traces to reach CloudWatch…")
        time.sleep(wait)
    start = dt.datetime.fromisoformat(result["started_at"]) - dt.timedelta(minutes=5)
    end = dt.datetime.fromisoformat(result["finished_at"]) + dt.timedelta(minutes=30)
    result["quality"] = batch_evaluate(region, result["runtime_id"], [s["session_id"] for s in result["sessions"]],
                                       start, end, f"router_eval_{result['run_id']}", "Model Escalation Router — E10 benchmark run",
                                       {s["session_id"]: s["case_id"] for s in result["sessions"]})
    save(result)
    print(f"Quality scores added to eval/results/{result['run_id']}/report.html (and report.md)")


def batch_evaluate(region: str, runtime_id: str, session_ids: list, start, end, name_prefix: str,
                   description: str, scenario_of: dict = None) -> dict:
    """Run an AgentCore batch evaluation over these sessions' traces and wait for it."""
    ev = boto3.client("bedrock-agentcore", region_name=region)
    # Name: letters, digits, '_' only (max 48); time suffix lets the same sessions be re-scored.
    name = f"{name_prefix}_{dt.datetime.now(dt.timezone.utc):%H%M%S}".replace("-", "_")[:48]
    resp = ev.start_batch_evaluation(
        batchEvaluationName=name,
        description=description[:200],
        evaluators=[{"evaluatorId": e} for e in EVALUATORS],
        dataSourceConfig={"cloudWatchLogs": {
            "serviceNames": [f"{runtime_id.rsplit('-', 1)[0]}.DEFAULT"],
            "logGroupNames": ["aws/spans", f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT"],
            "filterConfig": {"sessionIds": session_ids,
                             "timeRange": {"startTime": start, "endTime": end}}}},
        **({"evaluationMetadata": {"sessionMetadata": [{"sessionId": sid, "testScenarioId": sc}
                                                       for sid, sc in scenario_of.items()]}} if scenario_of else {}),
    )
    bid = resp.get("batchEvaluationId")
    print(f"Batch evaluation {bid} started; waiting…")
    while True:
        b = ev.get_batch_evaluation(batchEvaluationId=bid)
        status = b["status"]
        prog = b.get("evaluationResults") or {}
        print(f"  {status}: {prog.get('numberOfSessionsCompleted', 0)}/{prog.get('totalNumberOfSessions', '?')} sessions")
        if status not in ("PENDING", "IN_PROGRESS"):
            break
        time.sleep(30)
    b = json.loads(json.dumps(b, default=str))
    b.pop("ResponseMetadata", None)
    return {"batch_evaluation_id": bid, "status": b["status"],
            "summary": (b.get("evaluationResults") or {}).get("evaluatorSummaries"),
            "sessions": b.get("evaluationResults"), "errors": b.get("errorDetails"), "raw": b,
            "per_session": fetch_session_results(region, b)}


def fetch_session_results(region: str, batch: dict) -> dict:
    """Per-session judge scores and failure reasons from the batch evaluation's results log.

    → {session_id: {"scores": {evaluator: [score, ...]}, "errors": [message, ...]}}
    """
    cw = (batch.get("outputConfig") or {}).get("cloudWatchConfig") or {}
    if not cw.get("logGroupName") or not cw.get("logStreamName"):
        return {}
    logs = boto3.client("logs", region_name=region)
    out = collections.defaultdict(lambda: {"scores": collections.defaultdict(list), "by_trace": {}, "explain": {},
                                           "errors": []})
    token = None
    while True:
        kw = {"nextToken": token} if token else {"startFromHead": True}
        resp = logs.get_log_events(logGroupName=cw["logGroupName"], logStreamName=cw["logStreamName"], **kw)
        for e in resp["events"]:
            try:
                d = json.loads(e["message"])
            except ValueError:
                continue
            attrs = d.get("attributes") or {}
            sid = attrs.get("session.id") or d.get("session.id")
            if not sid:
                continue
            ev = next((k for k in d if k.startswith("Builtin.") or k.startswith("ThirdParty.")), None)
            if ev is not None:
                out[sid]["scores"][ev].append(d[ev])
                if d.get("traceId"):
                    out[sid]["by_trace"].setdefault(d["traceId"], {})[ev] = d[ev]
                    why = attrs.get("gen_ai.evaluation.explanation") or d.get("gen_ai.evaluation.explanation")
                    if why:
                        out[sid]["explain"].setdefault(d["traceId"], {})[ev] = str(why)[:400]
            elif attrs.get("error.message") or d.get("error.message"):
                out[sid]["errors"].append(attrs.get("error.message") or d.get("error.message"))
        if resp.get("nextForwardToken") == token:
            break
        token = resp.get("nextForwardToken")
    return json.loads(json.dumps(out))


def runtime_name(result: dict) -> str:
    # Trace service name is "<agent name>.<endpoint>"; the agent name is the Runtime id prefix.
    return result["runtime_id"].rsplit("-", 1)[0]


# --- report -------------------------------------------------------------------
def pct(a, b) -> str:
    return f"{100 * a / b:.0f}%" if b else "—"


def build_report(result: dict, older: dict = None) -> str:
    rows = [r for r in result["turns"]]
    n = len(rows)
    by = collections.Counter(r["verdict"] for r in rows)
    cost = sum(r["cost"] or 0 for r in rows)
    top = sum(r["cost_if_top_tier"] or 0 for r in rows)
    lines = [f"# Routing evaluation — run {result['run_id']}", "",
             f"Runtime `{result['runtime_id']}` · {result['region']} · {n} turns "
             f"({len(result['sessions'])} sessions, {result['runs']} run(s)) · started {result['started_at'][:19]}Z", ""]
    if result.get("mode") == "gateway":
        lines += ["Sent through the **model endpoint** (AgentCore Gateway, OpenAI Chat Completions): each turn "
                  "carries the earlier turns as messages.", ""]
        if result.get("skipped_cases"):
            lines += [f"Skipped (attachments; the endpoint is text only): {', '.join(result['skipped_cases'])}", ""]
    if result.get("stopped"):
        lines += [f"**Incomplete:** {result['stopped']}.", ""]
    lines += ["## Routing accuracy", "",
             f"- **Correct starting tier:** {by['ok']}/{n} ({pct(by['ok'], n)})",
             f"- **Under-routed** (started too low): {by['under']}  ·  **Over-routed** (started too high): "
             f"{by['over']}  ·  errors: {by['error']}", ""]

    lines += ["| Category | Turns | Correct | Under | Over |", "|---|---|---|---|---|"]
    cats = collections.defaultdict(collections.Counter)
    for r in rows:
        cats[r["category"]][r["verdict"]] += 1
    for cat, c in sorted(cats.items()):
        t = sum(c.values())
        lines.append(f"| {cat} | {t} | {c['ok']} ({pct(c['ok'], t)}) | {c['under']} | {c['over']} |")

    lines += ["", "**Expected vs. starting tier** (rows = expected, columns = actual start)", "",
              "| expected \\ started | 1 | 2 | 3 | error |", "|---|---|---|---|---|"]
    for e in (1, 2, 3):
        c = collections.Counter(r["start_tier"] for r in rows if r["expected_tier"] == e)
        lines.append(f"| {e} | {c[1]} | {c[2]} | {c[3]} | {c[None]} |")

    docs = [r for r in rows if r.get("expected_doc_task")]
    if docs:
        ok = sum(r["doc_task"] == r["expected_doc_task"] for r in docs)
        lines += ["", f"- **Document task detected correctly:** {ok}/{len(docs)} ({pct(ok, len(docs))})"]
    esc = sum(1 for r in rows if r.get("escalation_path") and len(r["escalation_path"]) > 1)
    lines += [f"- **Escalated after the judge:** {esc}/{n} ({pct(esc, n)})"]
    if result["runs"] > 1:
        keys = collections.defaultdict(set)
        for r in rows:
            keys[(r["case_id"], r["turn"])].add(r["start_tier"])
        stable = sum(len(v) == 1 for v in keys.values())
        lines += [f"- **Stability:** {stable}/{len(keys)} turns started on the same tier in every run"]

    mix = collections.Counter(r["final_model"] for r in rows if r["final_model"])
    lines += ["", "## Cost and estimated savings", "",
              f"- **Actual cost:** ${cost:.4f}  ·  **Estimated cost if every answer came from the top tier:** "
              f"${top:.4f}  ·  **Estimated savings:** ${top - cost:.4f} ({pct(top - cost, top)})",
              "  - *Estimate: the same answer tokens priced at the top tier; a different model's output length differs.*",
              "- **Answering-model mix:** " + ", ".join(f"{m} {v} ({pct(v, n)})" for m, v in mix.most_common()), ""]

    lines += quality_lines(result, rows, f"*Not scored yet — run `eval/run_eval.py score {result['run_id']}`.*")

    misses = [r for r in rows if r["verdict"] != "ok"]
    misses = [r for r in rows if r["verdict"] != "ok"]
    if misses:
        lines += ["", "## Turns not on the expected tier", "",
                  "| Case | Turn | Expected | Started | Score | First pass | doc_task | Error |", "|---|---|---|---|---|---|---|---|"]
        for r in misses:
            exp = f"{r['expected_tier']}" + (f" ({r['acceptable'][0]}–{r['acceptable'][1]})" if r["acceptable"] else "")
            fp = (r.get("first_pass") or {}).get("score")
            lines.append(f"| {r['case_id']} | {r['turn']} | {exp} | {r['start_tier']} | {r['score']} | "
                         f"{'' if fp is None else fp} | {r.get('doc_task') or ''} | {r.get('error') or ''} |")

    if older:
        prev = {(r["case_id"], r["turn"], r["run"]): r for r in older["turns"]}
        changed = [(prev[k], r) for r in rows for k in [(r["case_id"], r["turn"], r["run"])]
                   if k in prev and prev[k]["start_tier"] != r["start_tier"]]
        lines += ["", f"## Changes since run {older['run_id']}", ""]
        if not changed:
            lines.append("No turn changed its starting tier.")
        else:
            lines += ["| Case | Turn | Expected | Before | Now | Verdict before → now |", "|---|---|---|---|---|---|"]
            for p, r in changed:
                lines.append(f"| {r['case_id']} | {r['turn']} | {r['expected_tier']} | {p['start_tier']} | "
                             f"{r['start_tier']} | {p['verdict']} → {r['verdict']} |")
    return "\n".join(lines) + "\n"


def quality_lines(result: dict, rows: list, not_scored: str) -> list:
    """Answer-quality section: judge averages, quality by answering model, sessions not evaluated."""
    q = result.get("quality")
    lines = ["## Answer quality (AgentCore Evaluations, LLM-as-a-Judge)", ""]
    if not q:
        return lines + [not_scored]
    lines.append(f"Batch evaluation `{q['batch_evaluation_id']}` · status **{q['status']}**")
    for s in q.get("summary") or []:
        avg = (s.get("statistics") or {}).get("averageScore")
        lines.append(f"- **{s.get('evaluatorId')}:** average {avg if avg is None else round(avg, 3)} "
                     f"over {s.get('totalEvaluated')} evaluated ({s.get('totalFailed', 0)} failed)")
    if q.get("errors"):
        lines.append(f"- Errors: {q['errors']}")
    per = q.get("per_session") or {}
    if per:
        models = collections.defaultdict(set)
        model_of_trace = {r["trace_id"]: r["final_model"] for r in rows if r.get("trace_id")}
        for r in rows:
            models[r["session_id"]].add(r["final_model"])
        by_model = collections.defaultdict(lambda: collections.defaultdict(list))
        for sid, res in per.items():
            unmatched = collections.defaultdict(list)
            for tid, scores in (res.get("by_trace") or {}).items():
                for ev_id, val in scores.items():
                    if tid in model_of_trace:  # per turn: the model that answered that trace
                        by_model[model_of_trace[tid]][ev_id].append(val)
                    else:
                        unmatched[ev_id].append(val)
            if not res.get("by_trace"):  # results collected before per-trace scores were kept
                unmatched = res.get("scores", {})
            if unmatched:  # older turns without a trace id: attribute by session when it used one model
                m = next(iter(models[sid])) if len(models.get(sid, ())) == 1 else "mixed (multi-turn, several models)"
                for ev_id, vals in unmatched.items():
                    by_model[m][ev_id] += vals
        evs = sorted({e for d in by_model.values() for e in d})
        if evs:  # nothing to tabulate when no session was scored
            lines += ["", "**Quality by answering model** (does quality hold on cheaper models?)", "",
                      "| Answering model | " + " | ".join(e.split(".", 1)[-1] for e in evs) + " |",
                      "|---|" + "---|" * len(evs)]
            for m in sorted(by_model):
                cells = [f"{sum(v) / len(v):.2f} (n={len(v)})" if (v := by_model[m].get(e)) else "—" for e in evs]
                lines.append(f"| {m} | " + " | ".join(cells) + " |")
        case_of = {s["session_id"]: s.get("case_id") or f"session {s['session_id'][:8]}…" for s in result["sessions"]}
        failed = [(case_of.get(sid, sid), res["errors"][0]) for sid, res in per.items() if res.get("errors")]
        if failed:
            lines += ["", "**Sessions not evaluated**", "", "| Case / session | Reason |", "|---|---|"]
            lines += [f"| {c} | {msg} |" for c, msg in sorted(failed)]

    return lines


# --- traffic evaluation (E12 phase 1) ------------------------------------------
TRAFFIC_EXCLUDED_ACTORS = ("deploy",)  # deploy-script smoke tests; benchmark actors start with "eval-"


def parse_since(text: str) -> dt.timedelta:
    m = re.fullmatch(r"(\d+)\s*([mhd])", text.strip().lower())
    if not m:
        sys.exit(f"--since must look like 90m, 24h, or 7d (got {text!r}).")
    n, unit = int(m.group(1)), m.group(2)
    return {"m": dt.timedelta(minutes=n), "h": dt.timedelta(hours=n), "d": dt.timedelta(days=n)}[unit]


def query_turns(region: str, runtime_id: str, start, end) -> list:
    """Real (non-evaluation) turns in [start, end) — the full E11 per-turn record of each."""
    logs = boto3.client("logs", region_name=region)
    excluded = " ".join(f'and actor_id != "{a}"' for a in TRAFFIC_EXCLUDED_ACTORS)
    query = ("fields @timestamp, @message"
             f" | filter ispresent(Turns) and ispresent(session_id) and actor_id not like /^eval-/ {excluded}"
             " | sort @timestamp asc | limit 10000")
    qid = logs.start_query(logGroupName=f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT",
                           startTime=int(start.timestamp()), endTime=int(end.timestamp()), queryString=query)["queryId"]
    while True:
        r = logs.get_query_results(queryId=qid)
        if r["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
            break
        time.sleep(2)
    if r["status"] != "Complete":
        sys.exit(f"Logs Insights query {r['status']}.")
    turns = []
    for row in r["results"]:
        f = {c["field"]: c["value"] for c in row}
        try:
            d = json.loads(f.get("@message") or "{}")
        except ValueError:
            continue
        g = lambda k, default=None: d.get(k, default)
        turns.append({
            "timestamp": f.get("@timestamp"), "session_id": g("session_id"), "actor_id": g("actor_id"),
            "request_id": g("request_id"), "trace_id": g("trace_id"),
            "start_model": g("StartModel"), "final_model": g("FinalModel"),
            "start_tier": g("start_tier"), "final_tier": g("final_tier"),
            "score": g("score"), "difficulty": g("difficulty"), "reclassified": bool(g("reclassified")),
            "doc_task": g("doc_task"), "docs_full": g("docs_full"), "docs_cards": g("docs_cards"),
            "attachments": g("attachments"), "attachment_tokens": g("attachment_tokens"),
            "cost": g("CostUSD"), "cost_if_top_tier": g("CostIfTopTierUSD"),
            "input_tokens": g("InputTokens"), "output_tokens": g("OutputTokens"), "latency_ms": g("LatencyMs"),
            "cache_read_tokens": g("CacheReadTokens", 0), "cache_write_tokens": g("CacheWriteTokens", 0),
            "escalations": g("Escalations", 0), "judge_scores": g("judge_scores") or [],
            "classifier_failopen": g("ClassifierFailOpen", 0), "judge_failopen": g("JudgeFailOpen", 0),
            "memory_errors": g("MemoryErrors", 0), "budget_cap_hit": g("BudgetCapHits", 0),
            "generation_error": g("generation_error", 0)})
    return turns


_SUB_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def user_pool_id(arg: str = None):
    """The UI's Cognito user pool: --user-pool, ROUTER_USER_POOL_ID, or ui-infra/outputs.json."""
    if arg or os.getenv("ROUTER_USER_POOL_ID"):
        return arg or os.getenv("ROUTER_USER_POOL_ID")
    try:
        return json.load(open(os.path.join(ROOT, "ui-infra", "outputs.json")))["RouterHostedUi"]["UserPoolId"]
    except Exception:
        return None


def resolve_user_names(region: str, pool_id: str, actor_ids) -> dict:
    """Map actor ids (Cognito `sub`) to emails at report time, read-only. The dashboards keep showing
    ids; only the locally generated reports show emails. Ids that are not Cognito subs (e.g. "deploy")
    or not found are left as ids. Needs cognito-idp:ListUsers on the pool."""
    if not pool_id:
        return {}
    cognito = boto3.client("cognito-idp", region_name=region)
    names = {}
    for sub in sorted({a for a in actor_ids if a and _SUB_RE.match(a)}):
        try:
            users = cognito.list_users(UserPoolId=pool_id, Filter=f'sub = "{sub}"', Limit=1,
                                       AttributesToGet=["email"]).get("Users", [])
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code", e.__class__.__name__)
            print(f"(user emails not resolved: {code} — showing ids; rebuild with `report` to retry)")
            return names
        attrs = {a["Name"]: a["Value"] for a in (users[0]["Attributes"] if users else [])}
        if attrs.get("email"):
            names[sub] = attrs["email"]
    return names


def traffic_eval(args) -> None:
    """Evaluate real sessions from a past time window (traces only — nothing is sent to the router)."""
    _, rt_id = runtime_arn(args.region)
    now = dt.datetime.now(dt.timezone.utc)
    end = now - dt.timedelta(minutes=TRACE_DELAY_MIN)  # leave time for the newest traces to arrive
    start = end - parse_since(args.since)
    turns = query_turns(args.region, rt_id, start, end)
    by_session = collections.OrderedDict()
    for t in turns:
        by_session.setdefault(t["session_id"], []).append(t)
    total = len(by_session)
    chosen = list(by_session)
    if total > args.max_sessions:  # batch-evaluation limit; random sample keeps the picture unbiased
        chosen = random.sample(chosen, args.max_sessions)
    run_id = f"traffic-{now:%Y%m%d-%H%M%S}"
    result = {"kind": "traffic", "run_id": run_id, "region": args.region, "runtime_id": rt_id,
              "volumes": args.volume,
              "window_start": start.isoformat(), "window_end": end.isoformat(), "sessions_in_window": total,
              "sessions": [{"session_id": sid} for sid in chosen],
              "turns": [t for sid in chosen for t in by_session[sid]], "quality": None}
    print(f"{total} real session(s), {len(turns)} turn(s) between {start:%Y-%m-%d %H:%M} and {end:%Y-%m-%d %H:%M} UTC"
          + (f"; evaluating a random sample of {len(chosen)}" if len(chosen) < total else ""))
    result["user_names"] = resolve_user_names(args.region, user_pool_id(args.user_pool),
                                              [t["actor_id"] for t in result["turns"]])
    if chosen:
        result["quality"] = batch_evaluate(args.region, rt_id, chosen, start - dt.timedelta(minutes=5),
                                           end + dt.timedelta(minutes=TRACE_DELAY_MIN), "router_traffic",
                                           f"Model Escalation Router — traffic evaluation {start:%Y-%m-%d %H:%M}–{end:%H:%M} UTC")
    save(result)
    print(f"Report: eval/results/{run_id}/report.html")


def build_traffic_report(result: dict) -> str:
    """Detailed traffic report — see eval/traffic_report.py."""
    import traffic_report
    return traffic_report.build(result)


# --- storage ------------------------------------------------------------------
def run_dir(run_id: str) -> str:
    return os.path.join(RESULTS_DIR, run_id)


def save(result: dict, older: dict = None) -> None:
    d = run_dir(result["run_id"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "results.json"), "w") as f:
        json.dump(result, f, indent=2, default=str)
    md = build_traffic_report(result) if result.get("kind") == "traffic" else build_report(result, older)
    with open(os.path.join(d, "report.md"), "w") as f:
        f.write(md)
    with open(os.path.join(d, "report.html"), "w") as f:
        f.write(md_to_html(md, f"Routing evaluation — {result['run_id']}"))


_INLINE = [(re.compile(r"\*\*(.+?)\*\*"), r"<strong>\1</strong>"),
           (re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])"), r"<em>\1</em>"),
           (re.compile(r"`([^`]+)`"), r"<code>\1</code>")]

_CSS = """body{font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;max-width:1100px;margin:32px auto;
padding:0 20px;color:#1f2933;line-height:1.5}h1{font-size:26px;border-bottom:2px solid #e4e7eb;padding-bottom:8px}
h2{font-size:20px;margin-top:32px;color:#102a43}table{border-collapse:collapse;margin:12px 0;font-size:14px}
th,td{border:1px solid #d9e2ec;padding:6px 10px;text-align:left}th{background:#f0f4f8}
tr:nth-child(even) td{background:#fafbfc}code{background:#f0f4f8;padding:1px 5px;border-radius:3px;font-size:13px}
li{margin:4px 0}em{color:#52606d}"""


def _inline(text: str) -> str:
    text = html.escape(text, quote=False)
    for rx, sub in _INLINE:
        text = rx.sub(sub, text)
    return text


def md_to_html(md: str, title: str) -> str:
    """Render the report's small Markdown subset (headings, lists, tables, emphasis) to one
    self-contained HTML page — same content as report.md, no external assets."""
    out, table, list_depth = [], [], 0

    def close_list(to=0):
        nonlocal list_depth
        while list_depth > to:
            out.append("</ul>"); list_depth -= 1

    def flush_table():
        if not table:
            return
        rows = [[c.strip() for c in r.strip().strip("|").split("|")] for r in table
                if not set(r.replace("|", "").strip()) <= set("-: ")]
        out.append("<table><thead><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in rows[0]) + "</tr></thead><tbody>")
        out.extend("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>" for r in rows[1:])
        out.append("</tbody></table>"); table.clear()

    for line in md.split("\n"):
        if line.startswith("|"):
            close_list(); table.append(line); continue
        flush_table()
        stripped = line.lstrip()
        if line.startswith("# "):
            close_list(); out.append(f"<h1>{_inline(line[2:])}</h1>")
        elif line.startswith("## "):
            close_list(); out.append(f"<h2>{_inline(line[3:])}</h2>")
        elif stripped.startswith("- "):
            depth = (len(line) - len(stripped)) // 2 + 1
            while list_depth < depth:
                out.append("<ul>"); list_depth += 1
            close_list(depth)
            out.append(f"<li>{_inline(stripped[2:])}</li>")
        elif not stripped:
            close_list()
        else:
            close_list(); out.append(f"<p>{_inline(stripped)}</p>")
    flush_table(); close_list()
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
            f"<style>{_CSS}</style></head><body>" + "\n".join(out) + "</body></html>\n")


def load(run_id: str) -> dict:
    path = os.path.join(run_dir(run_id), "results.json")
    if not os.path.exists(path):
        sys.exit(f"No results for run {run_id} ({path}).")
    return json.load(open(path))


def agent_cmd(args) -> None:
    """E18: the agent-task evaluation through the model endpoint (see eval/agent_eval.py)."""
    import agent_eval
    _, endpoint = gateway_invoker(args.region, args.token_file)
    call = agent_eval.endpoint_caller(endpoint, open(args.token_file).read().strip())
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S") + "-agent"
    started = dt.datetime.now(dt.timezone.utc)
    tasks, stopped = [], None
    for c in agent_eval.load_cases(set(args.only.split(",")) if args.only else None):
        try:
            rows = agent_eval.run_case(call, c, args.max_steps)
        except agent_eval.TokenRejected:
            stopped = f"the API token was rejected at {c['id']} (expired?); re-run the rest with --only"
            break
        tasks += rows
        for r in rows:
            print(f"{r['case_id']} t{r['turn']}: expected {r['expected_tier']} started {r['start_tier']} → "
                  f"{r['verdict']} · {r['steps']} steps" + (f"  ({r['error']})" if r["error"] else ""))
    result = {"run_id": run_id, "kind": "agent", "region": args.region, "started_at": started.isoformat(),
              "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(), "stopped": stopped, "tasks": tasks}
    os.makedirs(run_dir(run_id), exist_ok=True)
    with open(os.path.join(run_dir(run_id), "results.json"), "w") as f:
        json.dump(result, f, indent=2)
    with open(os.path.join(run_dir(run_id), "report.md"), "w") as f:
        f.write(agent_eval.build_report(result) + (f"\n**Incomplete:** {stopped}.\n" if stopped else ""))
    print(f"\nRun {run_id} saved to eval/results/{run_id}/")


def main() -> None:
    p = argparse.ArgumentParser(description="E10 routing evaluation")
    p.add_argument("--region", default=os.getenv("AWS_REGION", "us-west-2"))
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="send the cases to the deployed Runtime")
    r.add_argument("--runs", type=int, default=1, help="repeat each case (stability); default 1")
    r.add_argument("--only", help="comma-separated case ids")
    r.add_argument("--local", action="store_true",
                   help="run this working copy's router code directly (nothing deployed; routing and cost only)")
    r.add_argument("--gateway", action="store_true",
                   help="send the cases through the model endpoint (E16) as a standard client; routing and cost only")
    r.add_argument("--token-file", default=os.path.join(ROOT, ".api-token"),
                   help="--gateway: file with the API access token (default: router-service/.api-token)")
    s = sub.add_parser("score", help="add AgentCore Evaluations quality scores to a run")
    s.add_argument("run_id")
    tr = sub.add_parser("traffic", help="evaluate real sessions from a past time window (E12)")
    tr.add_argument("--since", default="24h", help="window length ending ~5 min ago: 90m, 24h, 7d (default 24h)")
    tr.add_argument("--max-sessions", type=int, default=500, help="random sample above this (batch limit 500)")
    tr.add_argument("--user-pool", help="Cognito user pool for resolving user emails (default: the UI's pool)")
    tr.add_argument("--volume", type=int, action="append",
                    help="monthly request volume to project costs at (repeatable; default 1,000,000 and 10,000,000)")
    ag = sub.add_parser("agent", help="coding-agent tasks with tools through the model endpoint (E18)")
    ag.add_argument("--only", help="comma-separated case ids (eval/agent/cases.yaml)")
    ag.add_argument("--token-file", default=os.path.join(ROOT, ".api-token"))
    ag.add_argument("--max-steps", type=int, default=12, help="tool-loop steps per task before giving up")
    rp = sub.add_parser("report", help="rebuild a run's report")
    rp.add_argument("run_id")
    rp.add_argument("--compare", help="earlier run id to diff against")
    args = p.parse_args()
    if args.cmd == "run":
        run_cases(args)
    elif args.cmd == "agent":
        agent_cmd(args)
    elif args.cmd == "score":
        score_run(args)
    elif args.cmd == "traffic":
        args.volume = args.volume or [1_000_000, 10_000_000]
        traffic_eval(args)
    else:
        result = load(args.run_id)
        q = result.get("quality")
        if q and "per_session" not in q and q.get("raw"):  # scored before per-session results were collected
            q["per_session"] = fetch_session_results(result["region"], q["raw"])
        if result.get("kind") == "traffic" and not result.get("user_names"):  # not resolved yet (or failed before)
            result["user_names"] = resolve_user_names(result["region"], user_pool_id(),
                                                      [t["actor_id"] for t in result["turns"]])
        save(result, load(args.compare) if args.compare else None)
        print(f"eval/results/{args.run_id}/report.html and report.md rebuilt")


if __name__ == "__main__":
    main()
