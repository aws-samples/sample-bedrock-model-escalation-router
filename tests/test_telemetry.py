"""Tests for E11 per-turn telemetry (EMF record). No AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import base64
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
sys.path.insert(0, os.path.dirname(__file__))
os.environ.setdefault("AWS_REGION", "us-west-2")

import agent  # noqa: E402
import memory  # noqa: E402
import telemetry  # noqa: E402
from test_attachment_routing import FakeRouting, verdict  # noqa: E402


def metric_names(doc, dims=None):
    for d in doc["_aws"]["CloudWatchMetrics"]:
        if d["Dimensions"] == [dims or []]:
            return {m["Name"] for m in d["Metrics"]}
    return set()


class BuildTests(unittest.TestCase):
    def test_routed_turn_metrics_and_dimensions(self):
        doc = telemetry.build({"turns": 1, "final_tier": 2, "start_tier": 1, "cost_usd": 0.01,
                               "cost_if_top_usd": 0.05, "final_model": "Claude Sonnet 4.6",
                               "start_model": "Nova Pro", "tier1_resolved": 0, "judge_score": None,
                               "request_id": "r1", "session_id": "s1", "actor_id": "a1"})
        self.assertEqual(metric_names(doc), {"Turns", "CostUSD", "CostIfTopTierUSD", "Tier1Resolved"})
        self.assertEqual(metric_names(doc, ["FinalModel"]), {"Turns", "CostUSD"})
        self.assertEqual(metric_names(doc, ["StartModel"]), {"Turns"})
        self.assertEqual((doc["FinalModel"], doc["StartModel"]), ("Claude Sonnet 4.6", "Nova Pro"))
        self.assertEqual((doc["final_tier"], doc["start_tier"]), (2, 1))  # tiers stay as properties
        self.assertEqual((doc["session_id"], doc["actor_id"], doc["request_id"]), ("s1", "a1", "r1"))
        self.assertEqual(doc["_aws"]["CloudWatchMetrics"][0]["Namespace"], "ModelRouter")

    def test_rejected_turn_has_no_tier_dimensions(self):
        doc = telemetry.build({"attachment_turn": 1, "attachment_rejected": 1, "rejection_reason": "pdf: x"})
        self.assertEqual(len(doc["_aws"]["CloudWatchMetrics"]), 1)
        self.assertEqual(metric_names(doc), {"AttachmentTurns", "AttachmentRejected"})

    def test_emit_never_raises(self):
        with mock.patch.object(telemetry, "build", side_effect=RuntimeError("boom")):
            telemetry.emit({"turns": 1})  # must not raise


class RouteRecordTests(unittest.TestCase):
    def test_trivial_turn_record(self):
        rec = {}
        FakeRouting(verdict(score=0)).run("hello", record=rec)
        self.assertEqual((rec["start_tier"], rec["final_tier"], rec["escalations"], rec["tier1_resolved"]),
                         (1, 1, 0, 1))
        self.assertEqual((rec["classifier_failopen"], rec["judge_failopen"], rec["judge_score"]), (0, 0, None))
        self.assertGreater(rec["input_tokens"], 0)
        self.assertEqual((rec["start_model"], rec["final_model"]),
                         (agent.MODEL_TIERS[1]["label"], agent.MODEL_TIERS[1]["label"]))
        top = agent.MODEL_TIERS[min(agent.MAX_ESCALATION_TIER, len(agent.MODEL_TIERS))]
        self.assertAlmostEqual(rec["cost_if_top_usd"], agent.estimate_cost(10, 5, top), places=6)  # answer tokens

    def test_judge_failopen_counted(self):
        f = FakeRouting(verdict(score=2))
        f.judge = lambda *a, **k: {"verdict": None, "in": 0, "out": 0}
        rec = {}
        f.run("explain tcp handshakes", record=rec)
        self.assertEqual((rec["judge_failopen"], rec["final_tier"]), (1, 1))

    def test_classifier_failopen_counted(self):
        rec = {}
        FakeRouting(None).run("anything", record=rec)
        self.assertEqual((rec["classifier_failopen"], rec["start_tier"]), (1, agent.FAILOPEN_TIER))


class RunTurnEmitTests(unittest.TestCase):
    def _run(self, *args, patches=()):
        f = FakeRouting(verdict(score=0))
        emitted = []
        ps = f.patches() + [mock.patch.object(telemetry, "emit", emitted.append),
                            mock.patch.object(memory, "get_history", lambda a, s: []),
                            mock.patch.object(memory, "get_documents", lambda a, s: []),
                            mock.patch.object(memory, "append_turn")] + list(patches)
        for p in ps:
            p.start()
        try:
            events = list(agent.run_turn(*args))
        finally:
            for p in ps:
                p.stop()
        return events, emitted

    def test_one_record_per_turn_without_content(self):
        _, emitted = self._run("my secret prompt", "s1", "user-1")
        self.assertEqual(len(emitted), 1)
        rec = emitted[0]
        self.assertEqual((rec["session_id"], rec["actor_id"], rec["turns"]), ("s1", "user-1", 1))
        self.assertNotIn("my secret prompt", json.dumps(telemetry.build(rec), default=str))

    def test_rejected_attachment_emits_rejection_without_file_name(self):
        bad = [{"name": "secret-merger.bin", "data_b64": base64.b64encode(b"\x00\x01").decode()}]
        events, emitted = self._run("x", "s1", "u", bad)
        self.assertEqual(events[0]["type"], "error")
        self.assertEqual(emitted[0]["attachment_rejected"], 1)
        self.assertNotIn("secret-merger", json.dumps(emitted[0]))

    def test_memory_errors_counted_as_delta(self):
        def failing_append(*a, **k):
            memory._count_error()
        _, emitted = self._run("hi", "s1", "u", patches=[mock.patch.object(memory, "append_turn", failing_append)])
        self.assertEqual(emitted[0]["memory_errors"], 2)  # user + assistant appends


if __name__ == "__main__":
    unittest.main()
