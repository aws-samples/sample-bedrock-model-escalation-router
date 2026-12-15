"""Tests for E16: the standard model API (OpenAI Chat Completions) on the router — request
detection, validation and mapping, the context limit, instructions on the core path, and the
standard response formats. Bedrock, Memory and the gateway are mocked — no AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import contextvars
import inspect
import json
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_REGION", "us-west-2")

import agent  # noqa: E402
import model_api  # noqa: E402
import model_api_request  # noqa: E402
from prompts import capability_classifier as cap_cls  # noqa: E402
from prompts import judge as judge_prompts  # noqa: E402

SONNET = "us.anthropic.claude-sonnet-4-6"


def verdict(score=0):
    ratings = {d: 0 for d in cap_cls.DIMENSIONS}
    ratings["reasoning"] = min(score, 2)
    return {"ratings": ratings, "score": score, "difficulty": "simple" if score <= cap_cls.TIER1_MAX else "moderate",
            "needs_history": False, "topic_changed": False, "doc_task": None}


def req(messages, **kw):
    return {"model": "router", "messages": messages, **kw}


def code_of(payload):
    try:
        model_api.parse_request(payload)
    except model_api.ApiError as e:
        return e.status, e.code, e.param
    return None


class Fake:
    """Patches the model calls in agent.py and records what each one received."""

    def __init__(self, score=0, judge_score=0.95):
        self.score, self.judge_score = score, judge_score
        self.calls = {"classify": [], "answer": [], "stream": [], "judge": []}

    def classify(self, prompt, doc_mode=False, **_kw):   # E17: labels
        self.calls["classify"].append(prompt)
        return {"verdict": verdict(self.score), "in": 10, "out": 5}

    def answer(self, prompt, model_id, history, doc_context=None, preamble=None, stable=True, **opts):
        self.calls["answer"].append({"prompt": prompt, "history": history, **opts})
        return {"text": "buffered answer", "in": 100, "out": 20}

    def stream(self, prompt, model_id, history, doc_context=None, preamble=None, stable=True, **opts):
        self.calls["stream"].append({"prompt": prompt, "history": history, **opts})
        yield "streamed ", None
        yield "answer", None
        yield "", (100, 20)

    def judge(self, prompt, candidate, documents=None, doc_task=None, **opts):
        self.calls["judge"].append({"prompt": prompt, **opts})
        return {"verdict": {"score": self.judge_score, "reason": "r"}, "in": 10, "out": 5}

    def patches(self):
        return [mock.patch.object(agent, "classify", self.classify),
                mock.patch.object(agent, "answer_buffered", self.answer),
                mock.patch.object(agent, "converse_stream", self.stream),
                mock.patch.object(agent, "judge", self.judge),
                mock.patch.object(agent.telemetry, "emit", lambda r: self.calls.setdefault("emit", []).append(r)),
                mock.patch.object(agent.memory, "append_turn", side_effect=AssertionError("no Memory writes")),
                mock.patch.object(agent.memory, "load_turn_context", side_effect=AssertionError("no Memory reads"))]

    def __enter__(self):
        self._ps = self.patches()
        for p in self._ps:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._ps:
            p.stop()


class Ctx:
    def __init__(self, headers=None, session_id="sess-1"):
        self.request_headers, self.session_id = headers, session_id


def call(payload, context=None):
    return asyncio.run(agent.invoke(payload, context))


def sse_body(resp) -> list:
    """Drain a StreamingResponse's body (Starlette iterates the sync body in a thread pool)."""
    async def drain():
        return [c async for c in resp.body_iterator]
    return [line for chunk in asyncio.run(drain()) for line in chunk.split("\n\n") if line]


def sse_json(lines):
    return [json.loads(line[6:]) for line in lines if line.startswith("data: {")]


class DetectionTests(unittest.TestCase):
    def test_messages_without_prompt_is_model_api(self):
        self.assertTrue(model_api.is_model_api({"messages": []}))
        self.assertFalse(model_api.is_model_api({"prompt": "hi"}))
        self.assertFalse(model_api.is_model_api({"prompt": "hi", "messages": []}))   # prompt wins (UI path)
        self.assertFalse(model_api.is_model_api("text"))

    def test_entrypoint_still_receives_context(self):
        # The AgentCore SDK passes the request context only to a second parameter named `context`.
        self.assertEqual(list(inspect.signature(agent.invoke).parameters)[:2], ["payload", "context"])

    def test_prompt_payload_still_streams_router_events(self):
        with Fake() as f:
            out = call({"prompt": "hello"})
            self.assertTrue(inspect.isasyncgen(out))

            async def drain():
                return [e async for e in out]
            with mock.patch.object(agent.memory, "load_turn_context",
                                   return_value=({"turns": [], "summary": None, "stable": True}, [])), \
                    mock.patch.object(agent.memory, "append_turn"):
                events = asyncio.run(drain())
        self.assertEqual([e["type"] for e in events], ["meta", "token", "token", "done"])
        call_ = dict(f.calls["stream"][0])
        md = call_.pop("request_metadata")                       # E17: the only addition — a label
        self.assertEqual(call_, {"prompt": "hello", "history": []})   # no E16 options
        self.assertEqual((md["client"], md["step"], md["attempt"]), ("hosted-ui", "answer", "1"))
        self.assertNotIn("client", f.calls["emit"][0])                               # UI record unchanged

    def test_prompt_payload_through_the_gateway_is_rejected(self):
        # The prompt payload takes its user/session from the payload: a gateway caller (identity
        # header set by the interceptor) must never reach it, whatever it claims.
        payload = {"prompt": "hi", "actor_id": "someone-else", "session_id": "their-session"}
        with Fake() as f, mock.patch.object(agent, "_invoke_prompt") as ui:
            for headers in ({model_api.USER_ID_HEADER: "user-sub"},
                            {model_api.USER_ID_HEADER.lower(): "user-sub"}):
                resp = call(payload, Ctx(headers))
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(json.loads(resp.body)["error"]["code"], "unsupported_request")
            ui.assert_not_called()
        self.assertEqual(f.calls["classify"], [])

    def test_prompt_payload_without_gateway_header_is_the_ui_path(self):
        with mock.patch.object(agent, "_invoke_prompt", return_value="ui") as ui:
            self.assertEqual(call({"prompt": "hi"}, Ctx({"Authorization": "x"})), "ui")
            self.assertEqual(call({"prompt": "hi"}, None), "ui")
        self.assertEqual(ui.call_count, 2)


class ParseTests(unittest.TestCase):
    def test_maps_latest_message_history_and_instructions(self):
        r = model_api.parse_request(req([
            {"role": "system", "content": "Answer as a securities lawyer."},
            {"role": "user", "content": "What is Rule 10b-5?"},
            {"role": "assistant", "content": "It prohibits fraud in securities trading."},
            {"role": "developer", "content": [{"type": "text", "text": "Cite sources."}]},
            {"role": "user", "content": [{"type": "text", "text": "Give an"}, {"type": "text", "text": "example."}]},
        ], stream=True, stream_options={"include_usage": True}, user="u-1"))
        self.assertEqual(r["prompt"], "Give an\nexample.")
        self.assertEqual(r["history"], [{"role": "user", "text": "What is Rule 10b-5?"},
                                        {"role": "assistant", "text": "It prohibits fraud in securities trading."}])
        self.assertEqual(r["instructions"], "Answer as a securities lawyer.\n\nCite sources.")
        self.assertTrue(r["stream"] and r["include_usage"])

    def test_consecutive_same_role_messages_are_joined(self):
        r = model_api.parse_request(req([{"role": "user", "content": "a"}, {"role": "user", "content": "b"},
                                         {"role": "assistant", "content": "c"}, {"role": "user", "content": "d"}]))
        self.assertEqual(r["history"], [{"role": "user", "text": "a\n\nb"}, {"role": "assistant", "text": "c"}])
        self.assertEqual(r["prompt"], "d")
        self.assertIsNone(r["instructions"])
        self.assertFalse(r["stream"])

    def test_rejections(self):
        u = [{"role": "user", "content": "hi"}]
        cases = {
            # E18: tool requests are served; malformed ones are still rejected with a specific error.
            "tools": (req(u, tools=[{"type": "function"}]), (400, "unsupported_tool", "tools[0]")),
            "sampling": (req(u, seed=7), (400, "unsupported_parameter", "seed")),
            "no model": ({"messages": u}, (400, None, "model")),
            "other model": (req(u) | {"model": "gpt-4o"}, (404, "model_not_found", "model")),
            "image part": (req([{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]),
                           (400, "unsupported_content", "messages[0].content")),
            "tool role": (req(u + [{"role": "tool", "content": "x"}]), (400, None, "tools")),
            "tool_calls": (req([{"role": "assistant", "content": "x", "tool_calls": []}] + u),
                           (400, None, "tools")),
            "null content": (req([{"role": "user", "content": None}]), (400, None, "messages[0].content")),
            "ends with assistant": (req(u + [{"role": "assistant", "content": "x"}]), (400, None, "messages")),
            "empty latest": (req([{"role": "user", "content": "  "}]), (400, None, "messages")),
            "only system": (req([{"role": "system", "content": "s"}]), (400, None, "messages")),
            "no messages": (req([]), (400, None, "messages")),
            "stream not bool": (req(u, stream="yes"), (400, None, "stream")),
            "options without stream": (req(u, stream_options={"include_usage": True}), (400, None, "stream_options")),
            "unknown option": (req(u, stream=True, stream_options={"x": 1}), (400, None, "stream_options")),
        }
        for name, (payload, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(code_of(payload), expected)


class ContextLimitTests(unittest.TestCase):
    def test_limit_is_smallest_window_minus_that_models_longest_answer(self):
        room = lambda t: (lambda m: m["context_window"] - m["max_output"])(  # noqa: E731
            agent.MODEL_CATALOG[agent.MODEL_TIERS[t]["model_id"]])
        ceiling = min(agent.MAX_ESCALATION_TIER, len(agent.MODEL_TIERS))
        self.assertEqual(model_api.context_limit(), min(room(t) for t in range(1, ceiling + 1)))
        with mock.patch.object(model_api_request, "MAX_ESCALATION_TIER", 1):   # only tier 1 reachable
            self.assertEqual(model_api.context_limit(), room(1))

    def test_default_tiers_limit(self):   # Nova Pro / Sonnet 4.6 / Opus 4.8 → Nova Pro bounds it
        with mock.patch.object(model_api_request, "MODEL_TIERS", __import__("config").build_tiers({})), \
                mock.patch.object(model_api_request, "MAX_ESCALATION_TIER", 3):
            self.assertEqual(model_api.context_limit(), 300_000 - 10_240)

    def test_every_catalog_model_has_a_context_window(self):
        for model_id, entry in agent.MODEL_CATALOG.items():
            self.assertIsInstance(entry.get("context_window"), int, model_id)
            self.assertIsInstance(entry.get("max_output"), int, model_id)
            self.assertLess(entry["max_output"], entry["context_window"], model_id)

    def test_oversized_request_gets_context_length_exceeded(self):
        with mock.patch.object(model_api_request, "context_limit", return_value=10):
            r = model_api.parse_request(req([{"role": "user", "content": "x" * 300}]))
            with self.assertRaises(model_api.ApiError) as cm:
                model_api.check_context(r)
        self.assertEqual((cm.exception.status, cm.exception.code), (400, "context_length_exceeded"))
        with Fake() as f, mock.patch.object(model_api_request, "context_limit", return_value=10):
            resp = call(req([{"role": "user", "content": "x" * 300}]), Ctx())
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(resp.body)["error"]["code"], "context_length_exceeded")
        self.assertEqual(f.calls["classify"], [])                    # rejected before any model call


class CorePathTests(unittest.TestCase):
    """Instructions reach the classifier, the answer model and the judge; routing is the same."""

    def run_api(self, messages, score=0, judge_score=0.95):
        with Fake(score, judge_score) as f:
            r = model_api.parse_request(req(messages))
            record = {}
            events = list(agent.run_model_api_turn(r, "user-sub", "sess-1", record))
        return f, events, record

    def test_instructions_on_every_step(self):
        f, events, _ = self.run_api([{"role": "system", "content": "Answer in Spanish."},
                                     {"role": "user", "content": "Explain TCP congestion control."}], score=4)
        self.assertIn("Answer in Spanish.", f.calls["classify"][0])
        self.assertIn("Explain TCP congestion control.", f.calls["classify"][0])
        self.assertTrue(f.calls["answer"][0]["system"].startswith(agent.ANSWER_SYSTEM_PROMPT))
        self.assertTrue(f.calls["answer"][0]["system"].endswith("Answer in Spanish."))
        self.assertFalse(f.calls["answer"][0]["windowed"])
        self.assertEqual(f.calls["judge"][0]["instructions"], "Answer in Spanish.")

    def test_without_instructions_classifier_sees_the_plain_message(self):
        f, _, _ = self.run_api([{"role": "user", "content": "hello"}])
        self.assertEqual(f.calls["classify"], ["hello"])          # same input as the UI path
        self.assertEqual(f.calls["stream"][0]["windowed"], False)
        self.assertNotIn("system", f.calls["stream"][0])

    def test_same_routing_as_ui_path(self):
        msgs = [{"role": "user", "content": "q1"}, {"role": "assistant", "content": "a1"},
                {"role": "user", "content": "Design a sharded rate limiter."}]
        f, api_events, _ = self.run_api(msgs, score=4, judge_score=0.4)
        with Fake(4, 0.4):
            ui_events = list(agent.route_events("Design a sharded rate limiter.",
                                                [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}]))
        meta = lambda ev: {k: v for k, v in next(e for e in ev if e["type"] == "meta").items()  # noqa: E731
                           if k != "request_id"}
        self.assertEqual(meta(api_events), meta(ui_events))
        self.assertEqual(f.calls["answer"][0]["history"],
                         [{"role": "user", "text": "q1"}, {"role": "assistant", "text": "a1"}])

    def test_telemetry_marks_client_and_identity_no_memory(self):
        f, _, record = self.run_api([{"role": "user", "content": "hello"}])
        self.assertEqual(f.calls["emit"], [record])
        self.assertEqual((record["client"], record["actor_id"], record["session_id"]),
                         ("model-api", "user-sub", "sess-1"))
        self.assertNotIn("hello", json.dumps(record))

    def test_judge_prompt_includes_instructions_only_when_given(self):
        self.assertEqual(judge_prompts.build_user_message("p", "a"), "USER PROMPT:\np\n\nCANDIDATE ANSWER:\na")
        self.assertEqual(judge_prompts.build_user_message("p", "a", instructions="Be brief."),
                         "APPLICATION INSTRUCTIONS:\nBe brief.\n\nUSER PROMPT:\np\n\nCANDIDATE ANSWER:\na")


class AnswerCallTests(unittest.TestCase):
    def agent_kwargs(self, history, **opts):
        with mock.patch.object(agent, "Agent") as A, mock.patch.object(agent, "BedrockModel"):
            agent._answer_agent(SONNET, history, "q", **opts)
        return A.call_args.kwargs

    def test_client_history_keeps_cache_points_past_the_memory_window(self):
        long = [{"role": r, "text": f"{r}{i}"} for i in range(agent.memory.HISTORY_MAX_TURNS) for r in ("user", "assistant")]
        self.assertNotIn("cachePoint", str(self.agent_kwargs(long)["messages"]))                 # UI: window folds
        self.assertIn("cachePoint", str(self.agent_kwargs(long, windowed=False)["messages"]))    # API: append-only

    def test_system_prompt(self):
        self.assertEqual(self.agent_kwargs([])["system_prompt"], agent.ANSWER_SYSTEM_PROMPT)
        self.assertEqual(self.agent_kwargs([], system="S")["system_prompt"], "S")


class ResponseTests(unittest.TestCase):
    def test_non_streaming_completion(self):
        with Fake() as f:
            resp = call(req([{"role": "user", "content": "hello"}]),
                        Ctx({"x-amzn-bedrock-agentcore-runtime-custom-userid": "sub-123"}))
        body = json.loads(resp.body)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual((body["object"], body["model"]), ("chat.completion", "router"))
        self.assertEqual(body["choices"][0]["message"], {"role": "assistant", "content": "streamed answer"})
        self.assertEqual(body["choices"][0]["finish_reason"], "stop")
        self.assertEqual(body["usage"]["total_tokens"], body["usage"]["prompt_tokens"] + body["usage"]["completion_tokens"])
        self.assertEqual(body["x_router"]["tier"], 1)
        self.assertEqual(body["x_router"]["model_id"], agent.MODEL_TIERS[1]["model_id"])
        self.assertEqual(f.calls["emit"][0]["actor_id"], "sub-123")      # identity from the gateway header

    def test_no_identity_header_uses_default_actor(self):
        with Fake() as f:
            call(req([{"role": "user", "content": "hello"}], user="spoofed"), Ctx({}))
        self.assertEqual(f.calls["emit"][0]["actor_id"], agent.DEFAULT_ACTOR_ID)   # `user` is never identity

    def test_validation_error_is_an_http_error(self):
        with Fake() as f:
            resp = call(req([{"role": "user", "content": "hi"}], seed=7), Ctx())
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(resp.body)["error"]["code"], "unsupported_parameter")
        self.assertEqual(f.calls["classify"], [])

    def test_generation_failure_is_a_server_error(self):
        def broken(*a, **k):
            raise RuntimeError("bedrock down")
            yield  # noqa: unreachable — makes this a generator
        with Fake() as f, mock.patch.object(agent, "converse_stream", broken):
            resp = call(req([{"role": "user", "content": "hello"}]), Ctx())
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(json.loads(resp.body)["error"]["type"], "server_error")
        self.assertNotIn("bedrock down", resp.body.decode())
        self.assertEqual(len(f.calls["emit"]), 1)

    def test_streaming_chunks_usage_and_done(self):
        with Fake():
            resp = call(req([{"role": "user", "content": "hello"}], stream=True,
                            stream_options={"include_usage": True}), Ctx())
            lines = sse_body(resp)
        self.assertEqual(resp.media_type, "text/event-stream")
        chunks = sse_json(lines)
        self.assertEqual(chunks[0]["choices"][0]["delta"], {"role": "assistant", "content": ""})
        self.assertEqual("".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"]),
                         "streamed answer")
        final = next(c for c in chunks if c["choices"] and c["choices"][0]["finish_reason"])
        self.assertEqual(final["choices"][0]["finish_reason"], "stop")
        self.assertIn("x_router", final)
        self.assertEqual(chunks[-1]["choices"], [])
        self.assertIn("total_tokens", chunks[-1]["usage"])
        self.assertEqual(len({c["id"] for c in chunks}), 1)
        self.assertEqual(lines[-1], "data: [DONE]")

    def test_streaming_without_usage_option_has_no_usage_chunk(self):
        with Fake():
            lines = sse_body(call(req([{"role": "user", "content": "hello"}], stream=True), Ctx()))
        self.assertTrue(all(c["choices"] for c in sse_json(lines)))

    def test_keepalive_while_waiting(self):
        def slow():
            time.sleep(0.35)
            yield {"type": "meta", "final_model": "M", "final_tier": 1, "difficulty": "simple", "score": 0,
                   "escalation_path": ["M"], "request_id": "r"}
            yield {"type": "token", "text": "hi"}
            yield {"type": "done", "cost": 0.0, "judge_scores": [], "cost_if_top_tier": 0.0, "latency_seconds": 0.3}
        with mock.patch.object(model_api, "KEEPALIVE_SECONDS", 0.1):
            lines = list(model_api.stream(slow(), {}, False, contextvars.copy_context()))
        self.assertGreaterEqual(lines.count(": keep-alive\n\n"), 2)
        self.assertEqual(lines[-1], "data: [DONE]\n\n")

    def test_streaming_error_after_start_is_an_error_chunk(self):
        def failing():
            yield {"type": "meta", "final_model": "M", "final_tier": 1, "difficulty": "simple", "score": 0,
                   "escalation_path": ["M"], "request_id": "r"}
            yield {"type": "error", "error": "generation failed: x"}
            yield {"type": "done", "cost": 0.0, "judge_scores": [], "cost_if_top_tier": 0.0, "latency_seconds": 0}
        lines = [x for x in model_api.stream(failing(), {}, False, contextvars.copy_context())]
        objs = [json.loads(x[6:]) for x in lines if x.startswith("data: {")]
        self.assertEqual(objs[-1]["error"]["type"], "server_error")
        self.assertFalse(any(o.get("choices") and o["choices"][0]["finish_reason"] for o in objs))
        self.assertEqual(lines[-1], "data: [DONE]\n\n")


class SdkPassThroughTests(unittest.TestCase):
    """Through the real AgentCore SDK app (in-process HTTP, no network port): the SDK passes the
    router's own responses through unchanged and hands it the gateway's identity header."""

    def setUp(self):
        from starlette.testclient import TestClient
        self.client = TestClient(agent.app)

    def test_http_json_stream_error_and_ui_path(self):
        hdr = {"X-Amzn-Bedrock-AgentCore-Runtime-Custom-UserId": "sub-9",
               "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "s" * 40}
        with Fake() as f, mock.patch.object(agent.memory, "load_turn_context",
                                            return_value=({"turns": [], "summary": None, "stable": True}, [])), \
                mock.patch.object(agent.memory, "append_turn"):
            r = self.client.post("/invocations", json=req([{"role": "user", "content": "hello"}]), headers=hdr)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["choices"][0]["message"]["content"], "streamed answer")
            self.assertEqual(f.calls["emit"][-1]["actor_id"], "sub-9")

            r = self.client.post("/invocations", json=req([{"role": "user", "content": "hello"}], stream=True))
            self.assertTrue(r.headers["content-type"].startswith("text/event-stream"))
            self.assertTrue(r.text.rstrip().endswith("data: [DONE]"))

            r = self.client.post("/invocations", json=req([{"role": "user", "content": "hi"}], n=2))
            self.assertEqual((r.status_code, r.json()["error"]["param"]), (400, "n"))

            r = self.client.post("/invocations", json={"prompt": "hello"})       # hosted-UI path
            events = [json.loads(line[6:]) for line in r.text.split("\n") if line.startswith("data: ")]
            self.assertEqual([e["type"] for e in events], ["meta", "token", "token", "done"])


def client_error(code, op="Converse"):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": "m"}}, op)


class ErrorMessageTests(unittest.TestCase):
    """#6: errors name the model and the Bedrock error code, and say what the caller can do."""

    def test_mapping(self):
        from strands.types.exceptions import ContextWindowOverflowException, ModelThrottledException
        wrapped = RuntimeError("event loop failed")
        wrapped.__cause__ = client_error("ModelTimeoutException")
        cases = [
            (client_error("ThrottlingException"), 429, "rate_limit_exceeded", "ThrottlingException"),
            (ModelThrottledException(str(client_error("ThrottlingException"))), 429, "rate_limit_exceeded", "Throttling"),
            (client_error("ServiceUnavailableException"), 503, "service_unavailable", "ServiceUnavailable"),
            (client_error("ModelNotReadyException"), 503, "service_unavailable", "ModelNotReady"),
            (wrapped, 504, "timeout", "ModelTimeoutException"),
            (client_error("ModelErrorException"), 502, "model_error", "ModelErrorException"),
            (client_error("AccessDeniedException"), 500, "model_access_denied", "administrator"),
            (client_error("ValidationException"), 500, "model_request_invalid", "ValidationException"),
            (ContextWindowOverflowException(client_error("ValidationException")), 400, "context_length_exceeded",
             "too long"),
            (RuntimeError("x"), 500, None, "RuntimeError"),
            ("generation failed: " + str(client_error("ThrottlingException", "ConverseStream")), 429,
             "rate_limit_exceeded", "ThrottlingException"),
        ]
        for err, status, code, text in cases:
            with self.subTest(repr(err)[:60]):
                e = model_api.answer_error(err, "Claude Sonnet 4.6")
                self.assertEqual((e.status, e.code), (status, code))
                self.assertIn(text, e.message)
                self.assertIn("Claude Sonnet 4.6", e.message)

    def test_unknown_model_wording(self):
        self.assertTrue(model_api.answer_error(None).message.startswith("The router failed while answering on "
                                                                         "the answer model"))
        self.assertTrue(model_api.answer_error(client_error("ThrottlingException")).message.startswith("The answer"))

    def test_buffered_answer_failure_names_the_lower_tier_model(self):
        def throttled(*a, **k):
            raise client_error("ThrottlingException")
        with Fake(score=4) as f, mock.patch.object(agent, "answer_buffered", throttled):
            resp = call(req([{"role": "user", "content": "Design a rate limiter."}]), Ctx())
        body = json.loads(resp.body)["error"]
        self.assertEqual((resp.status_code, body["code"]), (429, "rate_limit_exceeded"))
        start = cap_cls.tier_for(verdict(4), len(agent.MODEL_TIERS))
        self.assertLess(start, 3)                      # a judged (lower) tier, answered buffered
        self.assertIn(agent.MODEL_TIERS[start]["label"], body["message"])
        self.assertNotIn("emit", f.calls)              # same as the UI path: no record when the answer call raises

    def test_streamed_answer_failure_is_a_specific_error_chunk(self):
        def broken(*a, **k):
            raise client_error("ServiceUnavailableException", "ConverseStream")
            yield  # noqa: unreachable — makes this a generator
        with Fake(), mock.patch.object(agent, "converse_stream", broken):
            lines = sse_body(call(req([{"role": "user", "content": "hello"}], stream=True), Ctx()))
        err = sse_json(lines)[-1]["error"]
        self.assertEqual(err["code"], "service_unavailable")
        self.assertIn(agent.MODEL_TIERS[1]["label"], err["message"])
        self.assertEqual(lines[-1], "data: [DONE]")


if __name__ == "__main__":
    unittest.main()
