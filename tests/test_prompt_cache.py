"""Tests for E14 prompt caching: cache-point placement on the answer call, usage and cost
accounting with cache tokens, and telemetry. Bedrock is mocked — no AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_REGION", "us-west-2")

import agent  # noqa: E402
import config  # noqa: E402
import telemetry  # noqa: E402

NOVA = "us.amazon.nova-pro-v1:0"
SONNET = "us.anthropic.claude-sonnet-4-6"
LLAMA = "us.meta.llama3-3-70b-instruct-v1:0"   # no explicit caching on Bedrock
HISTORY = [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "yo"}]


def agent_messages(model_id, history=HISTORY, prompt="next", doc=None):
    with mock.patch.object(agent, "Agent") as A, mock.patch.object(agent, "BedrockModel"):
        _, content = agent._answer_agent(model_id, history, prompt, doc)
    return A.call_args.kwargs["messages"], content


class CachePointTests(unittest.TestCase):
    def test_cache_point_after_prior_conversation_current_message_untouched(self):
        msgs, content = agent_messages(SONNET, doc="<document>d</document>")
        self.assertEqual(msgs[-1]["content"], [{"text": "yo"}, {"cachePoint": {"type": "default"}}])
        self.assertEqual(msgs[0]["content"], [{"text": "hi"}])
        self.assertEqual(content, [{"text": "<document>d</document>"}, {"text": "next"}])

    def test_previous_turns_cache_point_is_repeated(self):
        long = HISTORY + [{"role": "user", "text": "q2"}, {"role": "assistant", "text": "a2"}]
        msgs, _ = agent_messages(NOVA, history=long)
        cp = {"cachePoint": {"type": "default"}}
        self.assertEqual([m["content"] for m in msgs],
                         [[{"text": "hi"}], [{"text": "yo"}, cp], [{"text": "q2"}], [{"text": "a2"}, cp]])
        prev, _ = agent_messages(NOVA)              # the previous turn put its point after "yo"
        self.assertEqual(prev[-1]["content"], [{"text": "yo"}, cp])

    def test_no_cache_points_once_history_window_is_full(self):
        n = agent.memory.HISTORY_MAX_TURNS
        turns = lambda k: [{"role": r, "text": f"{r}{i}"} for i in range(k) for r in ("user", "assistant")]  # noqa: E731
        full, _ = agent_messages(SONNET, history=turns(n))           # window full: next turn slides
        self.assertNotIn("cachePoint", str(full))
        below, _ = agent_messages(SONNET, history=turns(n - 1))      # next turn still has the same start
        self.assertIn("cachePoint", str(below))

    def test_no_cache_point_without_history_or_support(self):
        msgs, _ = agent_messages(SONNET, history=[])
        self.assertEqual(msgs, [])
        msgs, _ = agent_messages(LLAMA)
        self.assertEqual(msgs[-1]["content"], [{"text": "yo"}])

    def test_memory_history_not_mutated(self):
        msgs, _ = agent_messages(NOVA)
        self.assertNotIn("cachePoint", str(agent.memory.to_messages(HISTORY, "next")))
        self.assertIn("cachePoint", str(msgs))

    def test_nova_prefix_over_limit_gets_no_cache_point(self):
        big = [{"role": "user", "text": "x" * 60000}, {"role": "assistant", "text": "ok"}]
        self.assertIsNone(agent._cache_point(NOVA, agent.memory.to_messages(big, "q")[:-1]))
        self.assertIsNotNone(agent._cache_point(SONNET, agent.memory.to_messages(big, "q")[:-1]))

    def test_ttl_field_only_for_1h_on_models_that_accept_it(self):
        prior = agent.memory.to_messages(HISTORY, "q")[:-1]
        self.assertEqual(agent._cache_point(SONNET, prior), {"cachePoint": {"type": "default"}})
        with mock.patch.object(agent, "PROMPT_CACHE_TTL", "1h"):
            self.assertEqual(agent._cache_point(SONNET, prior), {"cachePoint": {"type": "default", "ttl": "1h"}})
            self.assertEqual(agent._cache_point(NOVA, prior), {"cachePoint": {"type": "default"}})


class UsageAndCostTests(unittest.TestCase):
    def test_usage_without_cache_is_unchanged(self):
        self.assertEqual(agent._usage({"inputTokens": 12, "outputTokens": 3}), (12, 3))

    def test_usage_total_input_includes_cache_tokens(self):
        u = {"inputTokens": 20, "outputTokens": 3, "cacheReadInputTokens": 1000, "cacheWriteInputTokens": 50}
        self.assertEqual(agent._usage(u), (1070, 3, 1000, 50))

    def test_cost_without_cache_is_unchanged(self):
        cfg = config.build_tiers()[2]
        self.assertEqual(agent.estimate_cost(1000, 100, cfg),
                         (1000 / 1000) * cfg["cost_per_1k_input"] + (100 / 1000) * cfg["cost_per_1k_output"])

    def test_cost_prices_cache_tokens_at_cache_rates(self):
        cfg = config.build_tiers()[2]                      # Claude: read 0.1×, write 1.25× (5m)
        rate = cfg["cost_per_1k_input"] / 1000
        expected = 20 * rate + 1000 * rate * 0.1 + 50 * rate * 1.25 + (3 / 1000) * cfg["cost_per_1k_output"]
        self.assertAlmostEqual(agent.estimate_cost(1070, 3, cfg, 1000, 50), expected, places=12)
        self.assertLess(agent.estimate_cost(1070, 3, cfg, 1000, 50), agent.estimate_cost(1070, 3, cfg))

    def test_buffered_answer_reports_cache_tokens_only_when_used(self):
        class R:
            class metrics:
                accumulated_usage = {"inputTokens": 20, "outputTokens": 3, "cacheReadInputTokens": 1000}

            def __str__(self):
                return "A."
        fake = lambda *a, **k: (type("Ag", (), {"__call__": lambda self, c: R()})(), [{"text": "q"}])  # noqa: E731
        with mock.patch.object(agent, "_answer_agent", fake):
            self.assertEqual(agent.answer_buffered("q", "m", []),
                             {"text": "A.", "in": 1020, "out": 3, "cache_read": 1000, "cache_write": 0})


class RoutingRecordTests(unittest.TestCase):
    """Routing is unchanged; cache tokens flow into the turn's cost, record, and metrics."""

    def run_turn(self, stream_usage):
        v = {"ratings": {}, "score": 0, "difficulty": "simple", "needs_history": False,
             "topic_changed": False, "doc_task": None}

        def stream(*a, **k):
            yield "hi", None
            yield "", stream_usage
        record = {}
        with mock.patch.object(agent, "classify", lambda p, d=False: {"verdict": v, "in": 0, "out": 0}), \
                mock.patch.object(agent, "converse_stream", stream):
            events = list(agent.route_events("hello", record=record))
        return events, record

    def test_trivial_turn_with_cache_tokens(self):
        events, rec = self.run_turn((1070, 3, 1000, 50))
        cfg = agent.MODEL_TIERS[1]
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertAlmostEqual(done["cost"], round(agent.estimate_cost(1070, 3, cfg, 1000, 50), 6), places=6)
        self.assertEqual((rec["cache_read_tokens"], rec["cache_write_tokens"], rec["input_tokens"]), (1000, 50, 1070))
        emf = telemetry.build(rec)
        self.assertEqual((emf["CacheReadTokens"], emf["CacheWriteTokens"]), (1000, 50))

    def test_turn_without_cache_has_no_cache_fields(self):
        _, rec = self.run_turn((12, 3))
        self.assertNotIn("cache_read_tokens", rec)
        self.assertNotIn("CacheReadTokens", telemetry.build(rec))


if __name__ == "__main__":
    unittest.main()
