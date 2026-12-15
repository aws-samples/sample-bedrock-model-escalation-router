"""Tests for the E18 agent-task evaluation runner (eval/agent_eval.py): it plays the agent loop,
answers tool calls from the fixture repository with scripted results, and records per-task routing.
A fake endpoint stands in for the router — no network calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "eval"))

import agent_eval as ae  # noqa: E402


def reply(tier, model, tool_calls=None, content="", path=None, cost=0.01):
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = [{"id": f"call_{i}", "type": "function",
                              "function": {"name": n, "arguments": json.dumps(a)}} for i, (n, a) in enumerate(tool_calls)]
    return {"choices": [{"message": msg, "finish_reason": "tool_calls" if tool_calls else "stop"}],
            "x_router": {"tier": tier, "model": model, "escalation_path": path or [model],
                         "cost_usd": cost, "cost_if_top_tier_usd": cost * 5}}


class FakeEndpoint:
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def __call__(self, messages):
        self.sent.append(json.loads(json.dumps(messages)))
        return self.replies.pop(0)


class RunnerTests(unittest.TestCase):
    def test_tool_loop_until_final_answer(self):
        api = FakeEndpoint([reply(1, "Nova Pro", [("read_file", {"path": "shop/inventory.py"})]),
                            reply(1, "Nova Pro", content="It returns the discounted stock value.")])
        case = {"id": "t", "category": "c", "turns": [{"prompt": "What does total_value return?", "expected_tier": 1}]}
        [row] = ae.run_case(api, case)
        self.assertEqual((row["start_tier"], row["verdict"], row["steps"]), (1, "ok", 2))
        self.assertEqual(row["tool_calls"], ["read_file"])
        self.assertTrue(row["one_model_in_loop"])
        tool_msg = api.sent[1][-1]
        self.assertEqual((tool_msg["role"], tool_msg["tool_call_id"]), ("tool", "call_0"))
        self.assertIn("def total_value", tool_msg["content"])          # read from the fixture repository
        self.assertEqual(api.sent[0][0]["role"], "system")

    def test_scripted_tests_fail_until_the_file_is_written(self):
        repo = ae.ScriptedRepo({"file": "shop/inventory.py", "output": "FAILED x"})
        self.assertIn("1 failed", repo.call("run_tests", {}))
        repo.call("write_file", {"path": "shop/inventory.py", "content": "fixed"})
        self.assertIn("passed", repo.call("run_tests", {}))
        self.assertEqual(repo.call("read_file", {"path": "shop/inventory.py"}), "fixed")   # writes stay in memory
        with open(os.path.join(ae.REPO_DIR, "shop", "inventory.py")) as f:
            self.assertIn("BUG", f.read())                                              # the fixture is untouched

    def test_paths_stay_inside_the_repository(self):
        repo = ae.ScriptedRepo()
        self.assertTrue(repo.call("read_file", {"path": "../../agent/config.py"}).startswith("error"))
        self.assertTrue(repo.call("read_file", {"path": "missing.py"}).startswith("error"))
        self.assertIn("shop/pricing.py", repo.call("list_files", {"path": "."}))

    def test_escalated_final_answer_and_start_tier(self):
        api = FakeEndpoint([reply(2, "Claude Sonnet 4.6", content="answer",
                                  path=["Nova Pro", "Claude Sonnet 4.6"])])
        case = {"id": "t", "category": "c", "turns": [{"prompt": "p", "expected_tier": 1}]}
        [row] = ae.run_case(api, case)
        self.assertEqual((row["start_tier"], row["escalated"], row["verdict"]), (1, True, "ok"))

    def test_each_user_request_is_a_task(self):
        api = FakeEndpoint([reply(1, "Nova Pro", content="a1"), reply(2, "Claude Sonnet 4.6", content="a2")])
        case = {"id": "t", "category": "c", "turns": [{"prompt": "p1", "expected_tier": 1},
                                                      {"prompt": "p2", "expected_tier": 1}]}
        rows = ae.run_case(api, case)
        self.assertEqual([(r["turn"], r["start_tier"], r["verdict"]) for r in rows], [(1, 1, "ok"), (2, 2, "over")])
        self.assertEqual([m["role"] for m in api.sent[1]], ["system", "user", "assistant", "user"])

    def test_step_limit_and_errors_are_recorded(self):
        api = FakeEndpoint([reply(1, "Nova Pro", [("list_files", {"path": "."})])] * 3)
        case = {"id": "t", "category": "c", "turns": [{"prompt": "p", "expected_tier": 1}]}
        [row] = ae.run_case(api, case, max_steps=3)
        self.assertIn("no final answer", row["error"])

    def test_cases_file_is_valid(self):
        cases = ae.load_cases()
        self.assertGreaterEqual(len(cases), 10)
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        for c in cases:
            for t in c["turns"]:
                self.assertIn(t["expected_tier"], (1, 2, 3), c["id"])
            if c.get("failing_test"):
                self.assertTrue(os.path.exists(os.path.join(ae.REPO_DIR, c["failing_test"]["file"])), c["id"])

    def test_report(self):
        api = FakeEndpoint([reply(1, "Nova Pro", content="a")])
        rows = ae.run_case(api, {"id": "t", "category": "c", "turns": [{"prompt": "p", "expected_tier": 1}]})
        md = ae.build_report({"run_id": "r", "started_at": "2026-12-14T00:00:00", "tasks": rows})
        self.assertIn("Correct starting tier:** 1/1", md)


if __name__ == "__main__":
    unittest.main()
