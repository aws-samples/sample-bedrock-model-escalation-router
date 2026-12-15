"""Tests for E18: tool calling through the model endpoint, routed per task — request translation,
task start / continue / final detection, the tier marker, escalation of the final answer, the
streaming top tier, Nova <thinking> removal, response formats, and that requests without tools are
untouched. Bedrock is mocked — no AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_REGION", "us-west-2")

import agent  # noqa: E402
import model_api  # noqa: E402
import model_api_request as mar  # noqa: E402
import request_labels as rl  # noqa: E402
from prompts import capability_classifier as cap_cls  # noqa: E402

TOOLS = [{"type": "function", "function": {"name": "read_file", "description": "Read a file.",
          "parameters": {"type": "object", "properties": {"path": {"type": "string"}}}}}]


def call_(cid, name="read_file", args=None):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args or {"path": "a.py"})}}


def req(messages, **kw):
    return {"model": "router", "messages": messages, "tools": TOOLS, **kw}


START = [{"role": "system", "content": "You are a coding agent."}, {"role": "user", "content": "Fix the bug."}]
CONT = START + [{"role": "assistant", "content": None, "tool_calls": [call_("rt2_tooluse_1")]},
                {"role": "tool", "tool_call_id": "rt2_tooluse_1", "content": "def f(): pass"}]


def verdict(score):
    return {"ratings": {d: 0 for d in cap_cls.DIMENSIONS}, "score": score, "difficulty": "x",
            "needs_history": False, "topic_changed": False, "doc_task": None}


def converse_reply(text="", uses=(), stop=None):
    content = ([{"text": text}] if text else []) + [{"toolUse": u} for u in uses]
    return {"output": {"message": {"role": "assistant", "content": content}},
            "stopReason": stop or ("tool_use" if uses else "end_turn"),
            "usage": {"inputTokens": 100, "outputTokens": 10}}


class ParseTests(unittest.TestCase):
    def test_translation_to_converse(self):
        r = mar.parse_request(req(CONT + [{"role": "user", "content": "Also add a test."}], tool_choice="required"))
        self.assertEqual(r["tools"][0]["toolSpec"]["name"], "read_file")
        self.assertEqual(r["tools"][0]["toolSpec"]["inputSchema"]["json"]["type"], "object")
        self.assertEqual(r["tool_choice"], {"any": {}})
        conv = r["conversation"]
        self.assertEqual([m["role"] for m in conv], ["user", "assistant", "user"])
        self.assertEqual(conv[1]["content"], [{"toolUse": {"toolUseId": "tooluse_1", "name": "read_file",
                                                           "input": {"path": "a.py"}}}])   # marker stripped
        self.assertEqual(conv[2]["content"][0]["toolResult"]["toolUseId"], "tooluse_1")       # merged with the text
        self.assertEqual(conv[2]["content"][1], {"text": "Also add a test."})
        self.assertEqual((r["task_start"], r["tier_marker"], r["prompt"]), (True, 2, "Also add a test."))
        self.assertEqual(r["history"], [{"role": "user", "text": "Fix the bug."},
                                        {"role": "assistant", "text": "[used tools: read_file]"}])
        self.assertEqual(r["instructions"], "You are a coding agent.")

    def test_continuation_carries_the_tier(self):
        r = mar.parse_request(req(CONT))
        self.assertEqual((r["task_start"], r["tier_marker"], r["prompt"]), (False, 2, "Fix the bug."))

    def test_tool_choice_forms(self):
        for choice, want in (("auto", None), (None, None), ("none", "none"),
                             ({"type": "function", "function": {"name": "read_file"}}, {"tool": {"name": "read_file"}})):
            with self.subTest(choice):
                self.assertEqual(mar.parse_request(req(START, tool_choice=choice))["tool_choice"], want)

    def test_rejections(self):
        cases = {
            "unknown tool result": req(START + [{"role": "tool", "tool_call_id": "nope", "content": "x"}]),
            "arguments not JSON": req(START + [{"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{bad"}}]},
                {"role": "tool", "tool_call_id": "c1", "content": "x"}]),
            "parallel_tool_calls false": req(START, parallel_tool_calls=False),
            "bad tool name": {**req(START), "tools": [{"type": "function", "function": {"name": "read file"}}]},
            "unknown tool_choice": req(START, tool_choice={"type": "function", "function": {"name": "other"}}),
            "ends with the assistant": req(START + [{"role": "assistant", "content": "done"}]),
            "tool_call_id on a user message": req([{"role": "user", "content": "x", "tool_call_id": "c"}]),
            "other fields still rejected": req(START, seed=7),
            "none after tool calls": req(CONT, tool_choice="none"),
        }
        for name, payload in cases.items():
            with self.subTest(name):
                with self.assertRaises(mar.ApiError) as cm:
                    mar.parse_request(payload)
                self.assertEqual(cm.exception.status, 400)

    def test_requests_without_tools_parse_exactly_as_before(self):
        payload = {"model": "router", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]}
        self.assertFalse(mar.is_tool_request(payload))
        self.assertEqual(mar.parse_request(payload), {"prompt": "q", "history": [], "instructions": "s",
                                                      "stream": False, "include_usage": False})

    def test_size_limit_counts_tool_definitions(self):
        big = {**req(START), "tools": [{"type": "function", "function": {"name": "t", "description": "x" * 3000}}]}
        with mock.patch.object(mar, "context_limit", return_value=500):
            with self.assertRaises(mar.ApiError) as cm:
                mar.check_context(mar.parse_request(big))
        self.assertEqual(cm.exception.code, "context_length_exceeded")


class Bedrock:
    """agent._brt stand-in: scripted converse replies and converse_stream event lists, recorded."""

    def __init__(self, replies=(), stream=None):
        self.replies, self.stream_events, self.calls = list(replies), stream, []

    def converse(self, **kw):
        self.calls.append(("converse", kw))
        return self.replies.pop(0)

    def converse_stream(self, **kw):
        self.calls.append(("stream", kw))
        return {"stream": iter(self.stream_events)}


class RoutingTests(unittest.TestCase):
    def run_route(self, payload, brt, score=2, judge_scores=(0.95,)):
        scores = list(judge_scores)
        seen = {"classify": 0, "judge": []}

        def classify(prompt, doc_mode=False, **k):
            seen["classify"] += 1
            return {"verdict": verdict(score), "in": 1, "out": 1}

        def judge(prompt, candidate, documents=None, doc_task=None, **k):
            seen["judge"].append((prompt, candidate, k.get("tool_calls")))
            return {"verdict": {"score": scores.pop(0), "reason": "r"}, "in": 1, "out": 1}
        record = {}
        with mock.patch.object(agent, "_brt", brt), mock.patch.object(agent, "classify", classify), \
                mock.patch.object(agent, "judge", judge):
            events = list(agent.route_tool_events(mar.parse_request(payload), record,
                                                  rl.Labels(user_sub="sub-1", client="model-api")))
        return events, seen, record

    def test_task_start_tool_call_returns_at_once_marked_with_the_tier(self):
        brt = Bedrock([converse_reply(uses=[{"toolUseId": "tu1", "name": "read_file", "input": {"path": "a.py"}}])])
        events, seen, record = self.run_route(req(START), brt, score=2)
        [calls] = [e["calls"] for e in events if e["type"] == "tool_calls"]
        self.assertEqual(calls, [{"id": "rt1_tu1", "name": "read_file", "arguments": json.dumps({"path": "a.py"})}])
        self.assertEqual(events[-1]["finish_reason"], "tool_calls")
        self.assertEqual((seen["classify"], seen["judge"]), (1, []))          # rated once, no judge on a tool call
        kw = brt.calls[0][1]
        self.assertEqual(kw["modelId"], agent.MODEL_TIERS[1]["model_id"])
        self.assertEqual(kw["toolConfig"]["tools"][0]["toolSpec"]["name"], "read_file")
        self.assertEqual(kw["system"][0]["text"], agent._answer_system("You are a coding agent."))
        self.assertEqual((kw["requestMetadata"]["step"], kw["requestMetadata"]["attempt"]), ("answer", "1"))
        self.assertEqual((record["task_step"], record["start_tier"]), ("start", 1))

    def test_continuation_stays_on_the_marked_tier_without_rating(self):
        brt = Bedrock([converse_reply(uses=[{"toolUseId": "tu2", "name": "read_file", "input": {}}])])
        events, seen, _ = self.run_route(req(CONT), brt, score=0)
        self.assertEqual(seen["classify"], 0)
        self.assertEqual(brt.calls[0][1]["modelId"], agent.MODEL_TIERS[2]["model_id"])
        self.assertEqual(brt.calls[0][1]["requestMetadata"]["step"], "tool-loop")
        self.assertEqual(next(e for e in events if e["type"] == "tool_calls")["calls"][0]["id"], "rt2_tu2")

    def test_continuation_without_marker_is_rated_again(self):
        unmarked = START + [{"role": "assistant", "content": None, "tool_calls": [call_("client_1")]},
                            {"role": "tool", "tool_call_id": "client_1", "content": "x"}]
        brt = Bedrock([converse_reply(uses=[{"toolUseId": "tu3", "name": "read_file", "input": {}}])])
        _, seen, record = self.run_route(req(unmarked), brt, score=2)
        self.assertEqual((seen["classify"], record["task_step"]), (1, "continue-rerated"))

    def test_final_answer_is_judged_with_the_tool_calls(self):
        brt = Bedrock([converse_reply(text="<thinking>plan</thinking>Fixed f() in a.py.")])
        events, seen, _ = self.run_route(req(CONT), brt)
        [(prompt, answer, calls)] = seen["judge"]
        self.assertEqual((prompt, answer), ("Fix the bug.", "Fixed f() in a.py."))   # <thinking> removed
        self.assertIn("read_file", calls)
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "token"), "Fixed f() in a.py.")
        self.assertEqual(events[-1]["finish_reason"], "stop")

    def test_weak_final_answer_moves_the_task_up(self):
        # Tier 2 answers weakly → re-asked on tier 3 (top, streams) → which calls a tool: the task moves up.
        stream = [{"contentBlockStart": {"contentBlockIndex": 0, "start": {"toolUse": {"toolUseId": "tu9", "name": "read_file"}}}},
                  {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": '{"path":'}}}},
                  {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"toolUse": {"input": ' "b.py"}'}}}},
                  {"contentBlockStop": {"contentBlockIndex": 0}},
                  {"messageStop": {"stopReason": "tool_use"}},
                  {"metadata": {"usage": {"inputTokens": 50, "outputTokens": 5}}}]
        brt = Bedrock([converse_reply(text="done?")], stream)
        events, seen, record = self.run_route(req(CONT), brt, judge_scores=(0.2,))
        self.assertEqual([k for k, _ in brt.calls], ["converse", "stream"])
        self.assertEqual(brt.calls[1][1]["modelId"], agent.MODEL_TIERS[3]["model_id"])
        self.assertEqual(brt.calls[1][1]["messages"], brt.calls[0][1]["messages"])     # same conversation re-asked
        [calls] = [e["calls"] for e in events if e["type"] == "tool_calls"]
        self.assertEqual((calls[0]["id"], calls[0]["arguments"]), ("rt3_tu9", '{"path": "b.py"}'))
        meta = next(e for e in events if e["type"] == "meta")
        self.assertEqual(len(meta["escalation_path"]), 2)
        self.assertEqual(record["escalations"], 1)
        self.assertEqual(brt.calls[1][1]["requestMetadata"]["step"], "answer")

    def test_top_tier_streams_text_and_drops_thinking(self):
        stream = [{"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "<think"}}},
                  {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "ing>x</thinking> All "}}},
                  {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "done."}}},
                  {"messageStop": {"stopReason": "end_turn"}}]
        brt = Bedrock([], stream)
        events, seen, _ = self.run_route(req(START), brt, score=9)
        self.assertEqual("".join(e["text"] for e in events if e["type"] == "token"), "All done.")
        self.assertEqual(seen["judge"], [])
        self.assertEqual(events[-1]["finish_reason"], "stop")

    def test_tier_without_tool_use_is_skipped(self):
        cat = {k: dict(v) for k, v in agent.MODEL_CATALOG.items()}
        cat[agent.MODEL_TIERS[1]["model_id"]].pop("tool_use", None)
        brt = Bedrock([converse_reply(uses=[{"toolUseId": "t", "name": "read_file", "input": {}}])])
        with mock.patch.object(agent, "MODEL_CATALOG", cat):
            self.run_route(req(START), brt, score=1)
        self.assertEqual(brt.calls[0][1]["modelId"], agent.MODEL_TIERS[2]["model_id"])

    def test_conversation_cache_point_only_where_the_model_accepts_it(self):
        r = mar.parse_request(req(CONT))   # the message before the last is a tool-only assistant reply
        spec = {"ttls": ("5m",)}
        nova, claude = agent.MODEL_TIERS[1]["model_id"], agent.MODEL_TIERS[2]["model_id"]
        with mock.patch.dict(agent.PROMPT_CACHE, {nova: spec, claude: spec}):
            n = agent._tool_kwargs(r, nova, "sys")
            c = agent._tool_kwargs(r, claude, "sys")
        self.assertFalse(any("cachePoint" in b for m in n["messages"] for b in m["content"]))
        self.assertTrue(any("cachePoint" in b for b in c["messages"][-2]["content"]))
        self.assertIn("cachePoint", n["system"][-1])                        # tools + system prefix: both
        self.assertNotIn("cachePoint", str(r["conversation"]))              # the parsed request is not modified

    def test_thinking_filter(self):
        for pieces, want in ((["<thinking>a</thinking>b"], "b"), (["hello"], "hello"), (["<", "b>"], "<b>"),
                             (["  <thinking>never closed"], ""), ([" plain <thinking> later"], " plain <thinking> later")):
            with self.subTest(pieces):
                f = agent._ThinkingFilter()
                self.assertEqual("".join(f.feed(p) for p in pieces) + f.flush(), want)


class TemperatureTests(unittest.TestCase):
    """`temperature` reaches the answering model only; the classifier and judge are unchanged."""

    def test_accepted_range(self):
        plain = {"model": "router", "messages": [{"role": "user", "content": "q"}]}
        for t in (0, 0.7, 1):
            with self.subTest(t):
                self.assertEqual(mar.parse_request({**plain, "temperature": t})["temperature"], float(t))
                self.assertEqual(mar.parse_request(req(START, temperature=t))["temperature"], float(t))
        for bad in (1.5, -0.1, "0.5", True):
            with self.subTest(bad):
                with self.assertRaises(mar.ApiError) as cm:
                    mar.parse_request({**plain, "temperature": bad})
                self.assertEqual(cm.exception.param, "temperature")
        self.assertNotIn("temperature", mar.parse_request(plain))
        self.assertNotIn("temperature", mar.parse_request({**plain, "temperature": None}))

    def test_answer_model_gets_it(self):
        model_id = agent.MODEL_TIERS[1]["model_id"]
        a, _ = agent._answer_agent(model_id, [], "q", temperature=0.0)
        b, _ = agent._answer_agent(model_id, [], "q")
        self.assertEqual(a.model.config.get("temperature"), 0.0)
        self.assertIsNone(b.model.config.get("temperature"))
        r = mar.parse_request(req(START, temperature=0.2))
        self.assertEqual(agent._tool_kwargs(r, model_id, "s")["inferenceConfig"], {"temperature": 0.2})
        self.assertNotIn("inferenceConfig", agent._tool_kwargs(mar.parse_request(req(START)), model_id, "s"))

    def test_routing_passes_it_to_answers_only(self):
        seen = {}

        def route(prompt, history=None, **k):
            seen.update(k)
            return iter([])
        with mock.patch.object(agent, "route_events", route), mock.patch.object(agent.telemetry, "emit"):
            list(agent.run_model_api_turn({"prompt": "p", "history": [], "instructions": None, "temperature": 0.3},
                                          "u", "s", {}))
        self.assertEqual(seen["temperature"], 0.3)
        with mock.patch.object(agent, "route_events", route), mock.patch.object(agent.telemetry, "emit"):
            seen.clear()
            list(agent.run_model_api_turn({"prompt": "p", "history": [], "instructions": None}, "u", "s", {}))
        self.assertNotIn("temperature", seen)


class EndpointTests(unittest.TestCase):
    def invoke(self, payload, events):
        captured = {}

        def tool_turn(req, actor_id, session_id, record, user_email=None):
            captured["req"] = req
            return iter(events)
        ctx = type("C", (), {"request_headers": {model_api.USER_ID_HEADER: "sub-1"}, "session_id": "s"})()
        with mock.patch.object(agent, "run_model_api_tool_turn", tool_turn), \
                mock.patch.object(agent, "run_model_api_turn", side_effect=AssertionError("tool path expected")):
            return asyncio.run(agent._invoke_model_api(payload, ctx)), captured

    META = {"type": "meta", "final_model": "Nova Pro", "final_tier": 1, "difficulty": "x", "score": 1,
            "escalation_path": ["Nova Pro"], "request_id": "r1"}
    DONE = {"type": "done", "cost": 0.01, "tokens": 5, "latency_seconds": 1, "judge_scores": [],
            "cost_if_top_tier": 0.05, "finish_reason": "tool_calls"}

    def test_json_response_with_tool_calls(self):
        resp, _ = self.invoke(req(START), [self.META, {"type": "tool_calls", "calls": [
            {"id": "rt1_t", "name": "read_file", "arguments": "{}"}]}, self.DONE])
        body = json.loads(resp.body)
        msg = body["choices"][0]["message"]
        self.assertEqual((body["choices"][0]["finish_reason"], msg["content"]), ("tool_calls", None))
        self.assertEqual(msg["tool_calls"], [{"id": "rt1_t", "type": "function",
                                              "function": {"name": "read_file", "arguments": "{}"}}])

    def test_stream_response_with_tool_calls(self):
        resp, _ = self.invoke(req(START, stream=True), [self.META, {"type": "tool_calls", "calls": [
            {"id": "rt1_t", "name": "read_file", "arguments": "{}"}]}, self.DONE])

        async def drain():
            return [c async for c in resp.body_iterator]
        lines = [line for chunk in asyncio.run(drain()) for line in chunk.split("\n\n") if line.startswith("data: {")]
        chunks = [json.loads(line[6:]) for line in lines]
        deltas = [c["choices"][0]["delta"] for c in chunks if c.get("choices")]
        self.assertIn({"tool_calls": [{"index": 0, "id": "rt1_t", "type": "function",
                                       "function": {"name": "read_file", "arguments": "{}"}}]}, deltas)
        self.assertEqual(chunks[-1]["choices"][0]["finish_reason"], "tool_calls")

    def test_requests_without_tools_take_the_existing_path(self):
        ctx = type("C", (), {"request_headers": {}, "session_id": "s"})()
        with mock.patch.object(agent, "run_model_api_tool_turn", side_effect=AssertionError("no tool path")), \
                mock.patch.object(agent, "run_model_api_turn", return_value=iter([])) as plain, \
                mock.patch.object(model_api, "complete", return_value=(200, {})):
            asyncio.run(agent._invoke_model_api({"model": "router", "messages": [{"role": "user", "content": "hi"}]}, ctx))
        plain.assert_called_once()

    def test_no_tool_capable_model_is_a_clear_error(self):
        with mock.patch.object(agent, "tool_tiers", return_value=[]):
            resp, _ = self.invoke(req(START), [])
        self.assertEqual((resp.status_code, json.loads(resp.body)["error"]["code"]), (500, "tools_unavailable"))


if __name__ == "__main__":
    unittest.main()
