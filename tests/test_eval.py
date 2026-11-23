"""Tests for eval/run_eval.py logic (E10). No AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "eval"))

import run_eval as ev  # noqa: E402


class VerdictTests(unittest.TestCase):
    def test_start_tier_from_escalation_path(self):
        self.assertEqual(ev.start_tier({"final_tier": 3, "escalation_path": ["Nova Pro", "Sonnet", "Opus"]}), 1)
        self.assertEqual(ev.start_tier({"final_tier": 2, "escalation_path": ["Sonnet"]}), 2)
        self.assertIsNone(ev.start_tier({}))

    def test_routing_verdict(self):
        self.assertEqual(ev.routing_verdict(1, None, 1), "ok")
        self.assertEqual(ev.routing_verdict(1, [1, 2], 2), "ok")
        self.assertEqual(ev.routing_verdict(3, [2, 3], 1), "under")
        self.assertEqual(ev.routing_verdict(1, None, 3), "over")
        self.assertEqual(ev.routing_verdict(1, None, None), "error")

    def test_parse_sse(self):
        lines = [b'data: {"type": "meta", "final_tier": 1}', b"", b"data: not-json", "data: {\"type\": \"done\"}"]
        self.assertEqual([e["type"] for e in ev.parse_sse(lines)], ["meta", "done"])


class CaseSetTests(unittest.TestCase):
    def test_case_files_are_valid(self):
        cases = ev.load_cases()
        self.assertGreater(len(cases), 0)
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        for c in cases:
            for t in c["turns"]:
                lo, hi = t.get("acceptable") or (t["expected_tier"], t["expected_tier"])
                self.assertTrue(lo <= t["expected_tier"] <= hi, c["id"])
                for a in t.get("attachments", []):
                    self.assertTrue(os.path.exists(os.path.join(ev.FIXTURES_DIR, a)), a)
                self.assertTrue(len(ev.attachment_payload(t.get("attachments"))) == len(t.get("attachments", [])))


def row(case, turn, expected, start, verdict, final_model="Nova Pro", cost=0.01, top=0.05, run=1, **kw):
    r = {"run": run, "case_id": case, "category": "cat", "turn": turn, "session_id": "s", "expected_tier": expected,
         "acceptable": None, "start_tier": start, "final_tier": start, "final_model": final_model,
         "escalation_path": [final_model], "score": 2, "ratings": {}, "first_pass": None, "reclassified": False,
         "expected_doc_task": None, "doc_task": None, "cost": cost, "cost_if_top_tier": top, "tokens": 10,
         "latency_s": 1.0, "judge_scores": [], "error": None, "verdict": verdict}
    r.update(kw)
    return r


class ReportTests(unittest.TestCase):
    def result(self, turns, quality=None):
        return {"run_id": "r2", "region": "us-west-2", "runtime_id": "router-X", "started_at": "2026-10-26T00:00:00",
                "runs": 1, "sessions": [{"session_id": "s", "case_id": "a", "run": 1}], "turns": turns,
                "quality": quality}

    def test_report_accuracy_savings_and_misses(self):
        rep = ev.build_report(self.result([row("a", 1, 1, 1, "ok"), row("b", 1, 1, 2, "over", "Claude Sonnet 4.6")]))
        self.assertIn("**Correct starting tier:** 1/2 (50%)", rep)
        self.assertIn("Over-routed** (started too high): 1", rep)
        self.assertIn("**Estimated savings:** $0.0800 (80%)", rep)
        self.assertIn("| b | 1 | 1 | 2 |", rep)
        self.assertIn("Not scored yet", rep)

    def test_report_quality_and_diff(self):
        q = {"batch_evaluation_id": "be-1", "status": "COMPLETED", "errors": None,
             "summary": [{"evaluatorId": "Builtin.Helpfulness", "statistics": {"averageScore": 0.8123},
                          "totalEvaluated": 2, "totalFailed": 0}]}
        older = self.result([row("a", 1, 1, 2, "over")])
        older["run_id"] = "r1"
        rep = ev.build_report(self.result([row("a", 1, 1, 1, "ok")], q), older)
        self.assertIn("**Builtin.Helpfulness:** average 0.812 over 2 evaluated", rep)
        self.assertIn("| a | 1 | 1 | 2 | 1 | over → ok |", rep)

    def test_runtime_service_name(self):
        self.assertEqual(ev.runtime_name({"runtime_id": "router-4MZ7FXHKF4"}), "router")


class TrafficTests(unittest.TestCase):
    def test_parse_since(self):
        self.assertEqual(ev.parse_since("90m"), ev.dt.timedelta(minutes=90))
        self.assertEqual(ev.parse_since("24h"), ev.dt.timedelta(hours=24))
        self.assertEqual(ev.parse_since("7d"), ev.dt.timedelta(days=7))
        with self.assertRaises(SystemExit):
            ev.parse_since("yesterday")

    def turn(self, sid, model, cost, top, ms, actor="user-1"):
        return {"session_id": sid, "actor_id": actor, "final_model": model, "cost": cost, "cost_if_top_tier": top,
                "latency_ms": ms, "escalations": 0, "start_model": model}

    def traffic(self, turns, quality=None, in_window=None):
        sids = sorted({t["session_id"] for t in turns})
        return {"kind": "traffic", "run_id": "traffic-x", "region": "us-west-2", "runtime_id": "router-X",
                "window_start": "2026-10-26T00:00:00", "window_end": "2026-10-27T00:00:00",
                "sessions_in_window": in_window or len(sids), "sessions": [{"session_id": s} for s in sids],
                "turns": turns, "quality": quality}

    def test_report_cost_mix_latency_quality(self):
        turns = [self.turn("a", "Nova Pro", 0.001, 0.02, 1000), self.turn("b", "Claude Opus 4.8", 0.03, 0.03, 9000, "u2")]
        q = {"batch_evaluation_id": "be", "status": "COMPLETED", "errors": None,
             "summary": [{"evaluatorId": "Builtin.Correctness", "statistics": {"averageScore": 0.95},
                          "totalEvaluated": 2, "totalFailed": 0}],
             "per_session": {"a": {"scores": {"Builtin.Correctness": [1.0]}, "errors": []},
                             "b": {"scores": {}, "errors": ["Span has an error status"]}}}
        rep = ev.build_traffic_report(self.traffic(turns, q, in_window=3))
        self.assertIn("| Sessions | 2 (random sample of 3 in the window) |", rep)
        self.assertIn("| Users | 2 |", rep)
        self.assertIn("| 1,000,000 | $15,500 | $25,000 | $9,500 | $114,000 |", rep)
        self.assertIn("| Estimated savings | $0.0190 (38%) |", rep)
        self.assertIn("| Cost per 1,000 requests | $15.50 routed vs. $25.00 all top tier |", rep)
        self.assertIn("| b | Span has an error status |", rep)

    def test_empty_window(self):
        self.assertIn("No real sessions in this window", ev.build_traffic_report(self.traffic([])))


class PerTurnQualityTests(unittest.TestCase):
    def test_multi_model_session_scores_attributed_per_turn(self):
        turns = [{"session_id": "s1", "actor_id": "u", "final_model": "Nova Pro", "trace_id": "t1", "cost": 0.001,
                  "cost_if_top_tier": 0.01, "latency_ms": 1000, "escalations": 0, "start_model": "Nova Pro"},
                 {"session_id": "s1", "actor_id": "u", "final_model": "Claude Sonnet 4.6", "trace_id": "t2", "cost": 0.01,
                  "cost_if_top_tier": 0.02, "latency_ms": 2000, "escalations": 0, "start_model": "Claude Sonnet 4.6"}]
        q = {"batch_evaluation_id": "be", "status": "COMPLETED", "errors": None, "summary": [],
             "per_session": {"s1": {"scores": {"Builtin.Correctness": [1.0, 0.5]},
                                    "by_trace": {"t1": {"Builtin.Correctness": 1.0}, "t2": {"Builtin.Correctness": 0.5}},
                                    "errors": []}}}
        r = {"kind": "traffic", "run_id": "traffic-x", "region": "us-west-2", "runtime_id": "router-X",
             "window_start": "2026-10-26T00:00:00", "window_end": "2026-10-27T00:00:00", "sessions_in_window": 1,
             "sessions": [{"session_id": "s1"}], "turns": turns, "quality": q}
        rep = ev.build_traffic_report(r)
        self.assertIn("| Nova Pro | 1 | 1.00 |", rep)
        self.assertIn("| Claude Sonnet 4.6 | 1 | 0.50 |", rep)
        self.assertNotIn("mixed", rep)


class UserNameTests(unittest.TestCase):
    def test_only_cognito_subs_are_looked_up_and_emails_shown(self):
        from unittest import mock
        sub = "b8c15320-7071-70d7-9c0c-c0dcbcef16a2"
        fake = mock.Mock()
        fake.list_users.return_value = {"Users": [{"Attributes": [{"Name": "email", "Value": "a@example.com"}]}]}
        with mock.patch.object(ev.boto3, "client", return_value=fake):
            names = ev.resolve_user_names("us-west-2", "pool", [sub, "deploy", "default", sub])
        self.assertEqual(names, {sub: "a@example.com"})
        self.assertEqual(fake.list_users.call_count, 1)        # deduplicated; non-sub ids skipped
        import traffic_report
        self.assertEqual(traffic_report._who(sub, names), "a@example.com")
        self.assertEqual(traffic_report._who("e8a17300-0000-0000-0000-000000000000", names), "e8a17300…")


if __name__ == "__main__":
    unittest.main()
