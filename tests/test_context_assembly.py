"""Tests for E15 append-only context assembly: the session documents block, the conversation's
fixed order, cache points, the session summary (compaction), and that routing is unchanged.
Bedrock and Memory are mocked — no AWS calls.

Run from router-service/:   .venv/bin/python -m unittest discover -s tests -v
"""

import datetime as dt
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "agent"))
os.environ.setdefault("AWS_REGION", "us-west-2")

import agent  # noqa: E402
import attachments as att  # noqa: E402
import memory  # noqa: E402
from test_attachment_routing import FakeRouting, meta_of, verdict  # noqa: E402

SONNET = "us.anthropic.claude-sonnet-4-6"
CP = {"cachePoint": {"type": "default"}}


def doc(name, text, doc_id):
    return att.Document(doc_id=doc_id, name=name, type="text", text=text, pages=None, tokens=att.estimate_tokens(text))


def as_stored(d, card="CARD"):
    return {"doc_id": d.doc_id, "name": d.name, "type": d.type, "pages": d.pages, "tokens": d.tokens,
            "card": card, "text": d.text}


def turns(k):
    return [{"role": r, "text": f"{r}{i}"} for i in range(k) for r in ("user", "assistant")]


class SessionDocumentsTests(unittest.TestCase):
    A, B = doc("a.txt", "Alpha text.", "a"), doc("b.txt", "Beta text.", "b")

    def test_upload_order_and_new_upload_is_appended(self):
        before, _, _ = agent._session_documents([], [as_stored(self.A)])
        after, full, cards = agent._session_documents([self.B], [as_stored(self.A)])
        self.assertTrue(after.startswith(before))            # earlier bytes unchanged (prompt caching)
        self.assertLess(after.index("a.txt"), after.index("b.txt"))
        self.assertEqual((full, cards), (["a.txt", "b.txt"], []))

    def test_block_is_identical_on_the_upload_turn_and_after(self):
        upload_turn, _, _ = agent._session_documents([self.A], [])
        next_turn, _, _ = agent._session_documents([], [as_stored(self.A)])
        self.assertEqual(upload_turn, next_turn)

    def test_oldest_beyond_budget_become_cards_newest_always_full(self):
        with mock.patch.object(agent, "ATTACHMENT_MAX_TOKENS", self.B.tokens):
            block, full, cards = agent._session_documents([self.B], [as_stored(self.A, card="Card of A")])
        self.assertEqual((full, cards), (["b.txt"], ["a.txt"]))
        self.assertIn('<document_summary name="a.txt"', block)
        self.assertIn("Card of A", block)
        self.assertNotIn("Alpha text.", block)

    def test_no_documents(self):
        self.assertEqual(agent._session_documents([], []), (None, [], []))


class ConversationOrderTests(unittest.TestCase):
    def test_preamble_opens_the_conversation_latest_message_last_unchanged(self):
        msgs = memory.to_messages(turns(1), "ok", preamble=["DOCS", "SUMMARY"])
        self.assertEqual(msgs[0]["content"], [{"text": "DOCS"}, {"text": "SUMMARY"}, {"text": "user0"}])
        self.assertEqual(msgs[-1], {"role": "user", "content": [{"text": "ok"}]})

    def test_prior_messages_are_append_only_between_folds(self):
        # Turn k+1's prior messages start with exactly turn k's prior messages (incl. cache points).
        def prior(k):
            with mock.patch.object(agent, "Agent") as A, mock.patch.object(agent, "BedrockModel"):
                agent._answer_agent(SONNET, turns(k), "q", preamble=["DOCS " * 600])
            return A.call_args.kwargs["messages"]
        for k in range(1, memory.HISTORY_MAX_TURNS - 1):
            a, b = prior(k), prior(k + 1)
            strip = lambda ms: [{**m, "content": [c for c in m["content"] if "cachePoint" not in c]} for m in ms]  # noqa: E731
            self.assertEqual(strip(b)[:len(a)], strip(a), k)

    def test_cache_point_right_after_preamble(self):
        with mock.patch.object(agent, "Agent") as A, mock.patch.object(agent, "BedrockModel"):
            _, content = agent._answer_agent(SONNET, turns(1), "q", preamble=["DOCS"])
        first = A.call_args.kwargs["messages"][0]["content"]
        self.assertEqual(first[:2], [{"text": "DOCS"}, CP])
        self.assertEqual(content, [{"text": "q"}])

    def test_first_turn_preamble_in_current_message(self):
        with mock.patch.object(agent, "Agent") as A, mock.patch.object(agent, "BedrockModel"):
            _, content = agent._answer_agent(SONNET, [], "Summarize this", preamble=["DOCS"])
        self.assertEqual(A.call_args.kwargs["messages"], [])
        self.assertEqual(content, [{"text": "DOCS"}, CP, {"text": "Summarize this"}])

    def test_unstable_window_keeps_preamble_point_only(self):
        with mock.patch.object(agent, "Agent") as A, mock.patch.object(agent, "BedrockModel"):
            agent._answer_agent(SONNET, turns(3), "q", preamble=["DOCS"], stable=False)
        msgs = A.call_args.kwargs["messages"]
        self.assertEqual(str(msgs).count("cachePoint"), 1)
        self.assertEqual(msgs[0]["content"][1], CP)


class RoutingWithContextTests(unittest.TestCase):
    """Routing is unchanged; only what the answer model sees moves."""

    def test_upload_turn_answer_sees_block_and_marker(self):
        f = FakeRouting(verdict(score=0, doc_task="summarize"))
        d = doc("contract.txt", "Clause 7: termination.", "c1")
        m = meta_of(f.run("Summarize this", docs=[d]))
        self.assertIn('<document name="contract.txt"', f.calls["answer"][0])
        self.assertTrue(f.calls["answer_prompt"][0].startswith("Summarize this\n\n[Attached: contract.txt"))
        self.assertEqual(m["doc_context"], {"full": ["contract.txt"], "cards": []})

    def test_short_reply_answer_prompt_is_exactly_the_message(self):
        f = FakeRouting(verdict(score=0))
        d = as_stored(doc("contract.txt", "Clause 7.", "c1"))
        f.run("ok", history=turns(1), stored=[d])
        self.assertEqual(f.calls["answer_prompt"], ["ok"])                  # nothing inserted next to it
        self.assertIn("Clause 7.", f.calls["stream"][0])                     # documents in the fixed block

    def test_summary_in_preamble_after_documents(self):
        f = FakeRouting(verdict(score=0))
        f.run("q", history=turns(1), stored=[as_stored(doc("a.txt", "Alpha.", "a"))], summary="Codename BLUEFIN.")
        seen = f.calls["stream"][0]
        self.assertLess(seen.index("Alpha."), seen.index("Codename BLUEFIN."))
        self.assertIn(agent.SUMMARY_HEADER, seen)

    def test_no_documents_no_summary_is_baseline(self):
        f = FakeRouting(verdict(score=0))
        f.run("hello")
        self.assertEqual((f.calls["stream"], f.calls["answer_prompt"]), ([None], ["hello"]))


def ev(text, role, t):
    return {"eventTimestamp": dt.datetime.fromtimestamp(t, dt.timezone.utc),
            "payload": [{"conversational": {"content": {"text": text}, "role": role.upper()}}]}


class SummaryContextTests(unittest.TestCase):
    def ctx(self, events, summary=None):
        def list_events(**kw):
            if kw.get("filter") == memory._IS_SUMMARY:
                return {"events": [] if not summary else [{"eventTimestamp": dt.datetime.now(dt.timezone.utc),
                        "payload": [{"json": {"content": {"summary": summary[0], "cutoff": summary[1]}}}]}]}
            return {"events": events}
        with mock.patch.object(memory, "AGENTCORE_MEMORY_ID", "m"), \
                mock.patch.object(memory._client, "list_events", side_effect=list_events):
            return memory.get_context("u", "s")

    def test_turns_after_cutoff_and_summary(self):
        events = [ev(f"m{i}", "user" if i % 2 == 0 else "assistant", 100 + i) for i in range(12)]
        c = self.ctx(events, summary=("SUM", 105.0))
        self.assertEqual([t["text"] for t in c["turns"]], [f"m{i}" for i in range(6, 12)])
        self.assertEqual((c["summary"], c["stable"]), ("SUM", True))

    def test_overflow_without_summary_is_recency_cut_and_unstable(self):
        n = 2 * memory.HISTORY_MAX_TURNS + 2
        events = [ev(f"m{i}", "user" if i % 2 == 0 else "assistant", 100 + i) for i in range(n)]
        c = self.ctx(events)
        self.assertEqual(len(c["turns"]), 2 * memory.HISTORY_MAX_TURNS)
        self.assertFalse(c["stable"])


class CompactionTests(unittest.TestCase):
    def history(self, k):
        return [{"role": r, "text": f"{r}{i}", "ts": 100.0 + 2 * i + (r == "assistant")}
                for i in range(k) for r in ("user", "assistant")]

    def test_fold_starts_only_when_window_reaches_limit_and_runs_in_background(self):
        n = memory.HISTORY_MAX_TURNS
        with mock.patch.object(memory, "AGENTCORE_MEMORY_ID", "m"), mock.patch.object(agent.threading, "Thread") as T:
            agent._maybe_compact("u", "s", self.history(n - 2), None)      # window n-1 turns: no fold
            T.assert_not_called()
            agent._maybe_compact("u", "s", self.history(n - 1), "OLD")     # window reaches n turns
        args = T.call_args.kwargs["args"]
        self.assertEqual((args[0], args[1], args[2]), ("u", "s", "OLD"))
        self.assertEqual(len(args[3]), 2 * agent.COMPACTION_FOLD_TURNS)  # oldest 5 turns folded
        T.return_value.start.assert_called_once()

    def test_compact_saves_summary_with_cutoff_of_last_folded_turn(self):
        folded = self.history(5)
        with mock.patch.object(agent, "_helper_call", return_value=("Codename BLUEFIN.", 100, 20)), \
                mock.patch.object(memory, "save_summary", return_value=True) as save, \
                mock.patch.object(agent.telemetry, "emit") as emit:
            agent._compact("u", "s", "OLD", folded)
        save.assert_called_once_with("u", "s", "Codename BLUEFIN.", folded[-1]["ts"])
        self.assertEqual(emit.call_args.args[0]["compactions"], 1)
        self.assertNotIn("turns", emit.call_args.args[0])               # not counted as a request

    def test_compact_failure_keeps_plain_window(self):
        with mock.patch.object(agent, "_helper_call", side_effect=RuntimeError("down")), \
                mock.patch.object(agent, "_retry", side_effect=RuntimeError("down")), \
                mock.patch.object(memory, "save_summary") as save, \
                mock.patch.object(agent.telemetry, "emit") as emit:
            agent._compact("u", "s", None, self.history(5))
        save.assert_not_called()
        self.assertEqual(emit.call_args.args[0]["compaction_failures"], 1)


if __name__ == "__main__":
    unittest.main()
