"""E18 agent-task evaluation: coding-agent traffic through the model endpoint.

    .venv/bin/python eval/run_eval.py agent [--only ag-01,ag-06] [--token-file .api-token] [--max-steps 12]

Plays a coding agent against the router's OpenAI-compatible endpoint (AgentCore Gateway): sends each
user request with four tools, executes the model's tool calls against eval/agent/repo with
scripted results (nothing is executed; writes stay in memory), returns the results, and repeats
until a final text answer. Records, per task (user request): the tier it started on vs.
expected_tier, the models the loop used, escalations, steps, cost and the all-top-tier estimate,
and the transcript (synthetic repository only) for review. Routing and cost only — quality is
reviewed by hand.
"""

from __future__ import annotations

import collections
import json
import os
import urllib.error
import urllib.request

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_DIR = os.path.join(HERE, "agent")
REPO_DIR = os.path.join(AGENT_DIR, "repo")
CASES = os.path.join(AGENT_DIR, "cases.yaml")
SYSTEM = ("You are a coding assistant working in the user's repository. Use the tools to inspect and "
          "change files and to run the tests. When you are done, reply with a short summary for the user.")

TOOLS = [
    {"type": "function", "function": {"name": "list_files", "description": "List files under a directory.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string", "description": "Directory, e.g. '.'"}},
                    "required": ["path"]}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read a text file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Create or overwrite a text file.",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "run_tests", "description": "Run the test suite and return the output.",
     "parameters": {"type": "object", "properties": {}}}},
]


class TokenRejected(Exception):
    pass


def load_cases(only: set = None) -> list:
    with open(CASES) as f:
        cases = yaml.safe_load(f) or []
    return [c for c in cases if not only or c["id"] in only]


class ScriptedRepo:
    """The fixture repository as the tools see it. Reads come from disk, writes stay in memory, and
    run_tests is scripted per case (fails until the named file has been written)."""

    def __init__(self, failing_test: dict = None):
        self.overlay, self.failing = {}, failing_test

    @staticmethod
    def _norm(path: str) -> str:
        p = os.path.normpath((path or ".").lstrip("/"))
        if p.startswith(".."):
            raise ValueError("path outside the repository")
        return "" if p == "." else p

    def _disk(self) -> list:
        out = []
        for root, _, files in os.walk(REPO_DIR):
            for fn in files:
                out.append(os.path.relpath(os.path.join(root, fn), REPO_DIR))
        return out

    def call(self, name: str, args: dict) -> str:
        try:
            if name == "list_files":
                base = self._norm(args.get("path", "."))
                files = sorted(set(self._disk()) | set(self.overlay))
                return "\n".join(f for f in files if not base or f == base or f.startswith(base + os.sep)) or "(empty)"
            if name == "read_file":
                p = self._norm(args["path"])
                if p in self.overlay:
                    return self.overlay[p]
                with open(os.path.join(REPO_DIR, p)) as f:
                    return f.read()
            if name == "write_file":
                p = self._norm(args["path"])
                self.overlay[p] = args.get("content", "")
                return f"wrote {p} ({len(self.overlay[p])} chars)"
            if name == "run_tests":
                if self.failing and self.failing["file"] not in self.overlay:
                    return "1 failed, 1 passed\n" + self.failing["output"]
                return f"{2 + len([p for p in self.overlay if p.startswith('tests')])} passed"
            return f"error: unknown tool {name}"
        except FileNotFoundError:
            return f"error: no such file {args.get('path')}"
        except Exception as e:   # bad arguments from the model are reported back, as a real agent would
            return f"error: {e}"


def endpoint_caller(url: str, token: str):
    def call(messages: list) -> dict:
        req = urllib.request.Request(url, method="POST", data=json.dumps(
            {"model": "router", "messages": messages, "tools": TOOLS}).encode(), headers={
            "Content-Type": "application/json", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=900) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise TokenRejected()
            raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")
    return call


def run_case(call, case: dict, max_steps: int = 12) -> list:
    """One case → one row per user request (task)."""
    repo = ScriptedRepo(case.get("failing_test"))
    messages = [{"role": "system", "content": SYSTEM}]
    rows = []
    for t, turn in enumerate(case["turns"], start=1):
        messages.append({"role": "user", "content": turn["prompt"]})
        steps, tiers, paths, models, cost, top, err, final, tool_calls = 0, [], [], [], 0.0, 0.0, None, "", []
        escalated = False
        while steps < max_steps:
            steps += 1
            try:
                body = call(messages)
            except TokenRejected:
                raise
            except Exception as e:
                err = str(e)
                break
            x = body.get("x_router") or {}
            tiers.append(x.get("tier"))
            paths.append(x.get("escalation_path") or [])
            models.append(x.get("model"))
            escalated = escalated or len(x.get("escalation_path") or []) > 1
            cost += x.get("cost_usd") or 0
            top += x.get("cost_if_top_tier_usd") or 0
            msg = body["choices"][0]["message"]
            calls = msg.get("tool_calls") or []
            if not calls:
                final = msg.get("content") or ""
                messages.append({"role": "assistant", "content": final})
                break
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for c in calls:
                fn = c.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except ValueError:
                    args = {}
                tool_calls.append(fn.get("name"))
                messages.append({"role": "tool", "tool_call_id": c.get("id"), "content": repo.call(fn.get("name"), args)})
        else:
            err = err or f"no final answer after {max_steps} steps"
        # The task's tier is chosen on its first request; that reply's escalation path (when its final
        # answer was re-asked higher) climbs one tier per extra model, as in eval/run_eval.start_tier.
        start = tiers[0] - (max(len(paths[0]), 1) - 1) if tiers and tiers[0] is not None else None
        lo, hi = turn.get("acceptable") or (turn["expected_tier"], turn["expected_tier"])
        verdict = "error" if start is None else "under" if start < lo else "over" if start > hi else "ok"
        loop_models = models[:-1] if escalated else models
        rows.append({
            "case_id": case["id"], "category": case["category"], "turn": t,
            "expected_tier": turn["expected_tier"], "acceptable": turn.get("acceptable"),
            "start_tier": start, "verdict": verdict, "steps": steps, "tool_calls": tool_calls,
            "models": models, "one_model_in_loop": len(set(m for m in loop_models if m)) <= 1,
            "escalated": escalated, "cost": round(cost, 6), "cost_if_top_tier": round(top, 6),
            "error": err, "prompt": turn["prompt"], "final_answer": final,
            "files_written": sorted(repo.overlay),
        })
    return rows


def build_report(result: dict) -> str:
    rows = result["tasks"]
    n = len(rows)
    by = collections.Counter(r["verdict"] for r in rows)
    cost, top = sum(r["cost"] for r in rows), sum(r["cost_if_top_tier"] for r in rows)
    pct = lambda a, b: f"{100 * a / b:.0f}%" if b else "—"  # noqa: E731
    lines = [f"# Agent-task evaluation — run {result['run_id']}", "",
             f"Model endpoint (coding-agent traffic) · {n} tasks · started {result['started_at'][:19]}Z", "",
             "## Routing", "",
             f"- **Correct starting tier:** {by['ok']}/{n} ({pct(by['ok'], n)}) · under {by['under']} · "
             f"over {by['over']} · errors {by['error']}",
             f"- **One model through the tool loop:** {sum(r['one_model_in_loop'] for r in rows)}/{n}",
             f"- **Escalated at the final answer:** {sum(r['escalated'] for r in rows)}/{n}",
             f"- **Steps per task:** {sum(r['steps'] for r in rows) / n:.1f} on average" if n else "",
             "", "## Cost", "",
             f"- **Actual:** ${cost:.4f} · **All top tier (estimate):** ${top:.4f} · "
             f"**Estimated savings:** ${top - cost:.4f} ({pct(top - cost, top)})", "",
             "## Tasks", "",
             "| Case | Turn | Expected | Started | Verdict | Steps | Models | Escalated | Cost | Error |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        exp = f"{r['expected_tier']}" + (f" ({r['acceptable'][0]}–{r['acceptable'][1]})" if r["acceptable"] else "")
        lines.append(f"| {r['case_id']} | {r['turn']} | {exp} | {r['start_tier']} | {r['verdict']} | {r['steps']} | "
                     f"{', '.join(dict.fromkeys(m for m in r['models'] if m))} | {'yes' if r['escalated'] else ''} | "
                     f"${r['cost']:.4f} | {r['error'] or ''} |")
    return "\n".join(lines) + "\n"
