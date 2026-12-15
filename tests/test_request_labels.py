"""Tests for E17: `requestMetadata` labels on every Bedrock call — what each call carries, that
values are cleaned to Bedrock's rules, that the requests are otherwise unchanged (routing cannot
drift), and the off switch. Bedrock is mocked — no AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import asyncio
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_REGION", "us-west-2")

import agent  # noqa: E402
import model_api  # noqa: E402
import request_labels as rl  # noqa: E402
from prompts import capability_classifier as cap_cls  # noqa: E402

BEDROCK_VALUE = re.compile(r"^[a-zA-Z0-9\s:_@$#=/+,\-.]{0,256}$")   # Converse API reference


def verdict(score=4):
    ratings = {d: 0 for d in cap_cls.DIMENSIONS}
    return {"ratings": ratings, "score": score, "difficulty": "moderate", "needs_history": False,
            "topic_changed": False, "doc_task": None}


class LabelValueTests(unittest.TestCase):
    def test_values_follow_bedrock_rules(self):
        lab = rl.Labels(user_sub="sub-1", user_email="a.perkins+x@example.com", session_id="s" * 300)
        md = lab.for_call("answer", "Claude Sonnet 4.6\nwith <tags>", 2)
        self.assertLessEqual(len(md), 16)
        for k, v in md.items():
            self.assertRegex(v, BEDROCK_VALUE, k)
        self.assertEqual(md["userId"], "a.perkins+x@example.com")          # @ . + are allowed
        self.assertEqual(len(md["sessionId"]), 256)                         # cut to Bedrock's maximum
        self.assertEqual(md["routeTier"], "Claude Sonnet 4.6_with _tags_")  # newline and <> replaced
        self.assertEqual(md["attempt"], "2")

    def test_user_id_falls_back_to_the_stable_id(self):
        for email in (None, "", "   "):
            with self.subTest(email):
                md = rl.Labels(user_sub="sub-1", user_email=email).for_call("classify")
                self.assertEqual((md["userId"], md["userSub"]), ("sub-1", "sub-1"))

    def test_absent_values_are_not_sent(self):
        md = rl.Labels(user_sub="sub-1").for_call("classify")
        self.assertNotIn("routeTier", md)
        self.assertNotIn("attempt", md)
        self.assertNotIn("sessionId", md)
        self.assertNotIn("requestId", md)
        self.assertEqual(md["requestedModel"], "router")

    def test_off_switch(self):
        with mock.patch.object(rl, "ENABLED", False):
            self.assertIsNone(rl.Labels(user_sub="u").for_call("answer", "m", 1))
        self.assertIsNone(rl.metadata(None, "classify"))


class BedrockCallTests(unittest.TestCase):
    """The label is one extra field; the rest of each request is exactly as before."""

    def test_helper_call_adds_only_request_metadata(self):
        resp = {"output": {"message": {"content": [{"text": "x"}]}}, "usage": {}}
        with mock.patch.object(agent, "_brt") as brt:
            brt.converse.return_value = resp
            agent._helper_call("sys", "user")
            agent._helper_call("sys", "user", {"userId": "u"})
        before, after = (c.kwargs for c in brt.converse.call_args_list)
        self.assertNotIn("requestMetadata", before)
        self.assertEqual(after.pop("requestMetadata"), {"userId": "u"})
        self.assertEqual(before, after)

    def test_answer_request_carries_it_through_strands(self):
        # Strands merges BedrockConfig.additional_args into the top level of the ConverseStream request.
        history = [{"role": "user", "text": "hi"}, {"role": "assistant", "text": "hello"}]
        model_id = agent.MODEL_TIERS[2]["model_id"]
        plain, _ = agent._answer_agent(model_id, history, "next")
        labelled, _ = agent._answer_agent(model_id, history, "next", request_metadata={"userId": "u", "step": "answer"})
        msgs = [{"role": "user", "content": [{"text": "next"}]}]
        sys_ = [{"text": agent.ANSWER_SYSTEM_PROMPT}]
        a = plain.model.format_request(msgs, system_prompt_content=sys_)
        b = labelled.model.format_request(msgs, system_prompt_content=sys_)
        self.assertNotIn("requestMetadata", a)
        self.assertEqual(b.pop("requestMetadata"), {"userId": "u", "step": "answer"})
        self.assertEqual(a, b)
        self.assertEqual(plain.messages, labelled.messages)          # same conversation and cache points

    def test_helpers_pass_their_step(self):
        lab = rl.Labels(user_sub="sub-1", session_id="s1")
        lab.set_request("req-1")
        seen = []

        def helper(system, user, md=None):
            seen.append(md)
            return "{}", 1, 1           # unparseable → each helper retries once (both calls labelled)
        with mock.patch.object(agent, "_helper_call", helper):
            agent.classify("q", labels=lab)
            agent.judge("q", "answer", labels=lab, model="Nova Pro", attempt=1)
            agent.make_card(type("D", (), {"name": "a.txt", "text": "body"})(), lab)
            with mock.patch.object(agent.memory, "save_summary", return_value=True), \
                    mock.patch.object(agent.telemetry, "emit"):
                agent._compact("sub-1", "s1", None, [{"role": "user", "text": "t", "ts": 1}], lab)
        steps = [(m["step"], m.get("routeTier"), m.get("attempt")) for m in seen]
        self.assertEqual(steps, [("classify", None, None)] * 2 + [("judge", "Nova Pro", "1")] * 2
                         + [("doc-card", None, None), ("summary", None, None)])
        self.assertTrue(all(m["requestId"] == "req-1" and m["userSub"] == "sub-1" for m in seen))

    def test_without_labels_helpers_send_none(self):
        seen = []
        with mock.patch.object(agent, "_helper_call", lambda s, u, md=None: seen.append(md) or ("{}", 1, 1)):
            agent.classify("q")
            agent.judge("q", "a")
        self.assertEqual(seen, [None] * 4)


class Routing:
    """Fake model steps that record what each received; the first judged answer is rejected."""

    def __init__(self, judge_scores=(0.2, 0.95)):
        self.scores = list(judge_scores)
        self.calls = []

    def classify(self, prompt, doc_mode=False, labels=None):
        self.calls.append(("classify", rl.metadata(labels, "classify")))
        return {"verdict": verdict(2), "in": 1, "out": 1}

    def answer(self, prompt, model_id, history, doc_context=None, preamble=None, stable=True, **opts):
        self.calls.append(("answer", opts.get("request_metadata")))
        return {"text": "a", "in": 1, "out": 1}

    def stream(self, prompt, model_id, history, doc_context=None, preamble=None, stable=True, **opts):
        self.calls.append(("stream", opts.get("request_metadata")))
        yield "a", (1, 1)

    def judge(self, prompt, candidate, documents=None, doc_task=None, labels=None, model=None, attempt=None, **_):
        self.calls.append(("judge", rl.metadata(labels, "judge", model, attempt)))
        return {"verdict": {"score": self.scores.pop(0), "reason": "r"}, "in": 1, "out": 1}

    def run(self, labels):
        with mock.patch.object(agent, "classify", self.classify), \
                mock.patch.object(agent, "answer_buffered", self.answer), \
                mock.patch.object(agent, "converse_stream", self.stream), \
                mock.patch.object(agent, "judge", self.judge):
            return list(agent.route_events("q", labels=labels))


class RoutingTests(unittest.TestCase):
    def test_every_call_of_a_request_is_labelled(self):
        r = Routing()
        lab = rl.Labels(user_sub="sub-1", user_email="a@example.com", session_id="s1")
        events = r.run(lab)
        rid = next(e for e in events if e["type"] == "meta")["request_id"]
        t1, t2 = agent.MODEL_TIERS[1]["label"], agent.MODEL_TIERS[2]["label"]
        self.assertEqual([(k, m["step"], m.get("routeTier"), m.get("attempt")) for k, m in r.calls], [
            ("classify", "classify", None, None),
            ("answer", "answer", t1, "1"), ("judge", "judge", t1, "1"),     # rejected → escalate
            ("answer", "answer", t2, "2"), ("judge", "judge", t2, "2")])    # accepted
        self.assertTrue(all(m["requestId"] == rid and m["userId"] == "a@example.com" for _, m in r.calls))

    def test_routing_is_identical_with_and_without_labels(self):
        def outcome(labels):
            events = Routing().run(labels)
            meta = next(e for e in events if e["type"] == "meta")
            return (meta["final_tier"], meta["escalation_path"], [e["text"] for e in events if e["type"] == "token"],
                    next(e for e in events if e["type"] == "done")["judge_scores"])
        self.assertEqual(outcome(None), outcome(rl.Labels(user_sub="sub-1")))
        with mock.patch.object(rl, "ENABLED", False):
            self.assertEqual(outcome(None), outcome(rl.Labels(user_sub="sub-1")))

    def test_off_switch_sends_no_labels(self):
        r = Routing()
        with mock.patch.object(rl, "ENABLED", False):
            r.run(rl.Labels(user_sub="sub-1"))
        self.assertEqual([m for _, m in r.calls], [None] * 5)


class EntryPointTests(unittest.TestCase):
    def test_ui_turn_labels_with_the_signed_in_email_identity_unchanged(self):
        seen = {}

        def route(*a, labels=None, **k):
            seen["labels"] = labels
            yield {"type": "done", "cost": 0, "tokens": 0}
        with mock.patch.object(agent, "route_events", route), \
                mock.patch.object(agent.memory, "load_turn_context",
                                  return_value=({"turns": [], "summary": None, "stable": True}, [])), \
                mock.patch.object(agent.memory, "append_turn") as append, \
                mock.patch.object(agent, "_maybe_compact") as compact, \
                mock.patch.object(agent.telemetry, "emit"):
            list(agent.run_turn("hi", "s1", "sub-1", None, "a@example.com"))
        md = seen["labels"].for_call("answer")
        self.assertEqual((md["userId"], md["userSub"], md["client"]), ("a@example.com", "sub-1", "hosted-ui"))
        self.assertEqual(append.call_args_list[0].args[:2], ("sub-1", "s1"))   # Memory still keyed on the sub
        self.assertIs(compact.call_args.args[4], seen["labels"])               # compaction labelled too

    def test_ui_payload_email_reaches_run_turn(self):
        with mock.patch.object(agent, "run_turn", return_value=iter([])) as rt:
            async def drain(gen):
                return [e async for e in gen]
            asyncio.run(drain(agent._invoke_prompt({"prompt": "hi", "session_id": "s", "actor_id": "u",
                                                     "user_email": "a@example.com"})))
        self.assertEqual(rt.call_args.args, ("hi", "s", "u", None, "a@example.com"))

    def test_model_api_takes_the_email_from_the_gateway_header(self):
        seen = {}

        def turn(req, actor_id, session_id, record, user_email=None):
            seen.update(actor=actor_id, email=user_email)
            return iter([])
        ctx = type("C", (), {"request_headers": {model_api.USER_ID_HEADER: "sub-1",
                                                 model_api.USER_EMAIL_HEADER.lower(): "a@example.com"},
                             "session_id": "sess"})()
        with mock.patch.object(agent, "run_model_api_turn", turn), \
                mock.patch.object(model_api, "complete", return_value=(200, {})):
            asyncio.run(agent._invoke_model_api({"model": "router", "messages": [{"role": "user", "content": "hi"}]},
                                                ctx))
        self.assertEqual(seen, {"actor": "sub-1", "email": "a@example.com"})

    def test_model_api_turn_labels(self):
        seen = {}

        def route(*a, labels=None, **k):
            seen["md"] = labels.for_call("answer")
            return iter([])
        with mock.patch.object(agent, "route_events", route), mock.patch.object(agent.telemetry, "emit"):
            list(agent.run_model_api_turn({"prompt": "p", "history": [], "instructions": None},
                                          "sub-1", "sess", {}, "a@example.com"))
        self.assertEqual((seen["md"]["client"], seen["md"]["userId"], seen["md"]["userSub"]),
                         ("model-api", "a@example.com", "sub-1"))


if __name__ == "__main__":
    unittest.main()
