"""Local repro (real Bedrock calls, nothing deployed): how follow-up flags, history re-rating and
the judge's context interact after earlier turns. Records classifier verdicts and judge reasons by
wrapping agent.classify / agent.judge in this script only.

Run from router-service/:  .venv/bin/python eval/scenarios/judge_context_repro.py [runs]
Outcomes vary run to run, so each scenario is repeated (default 3) and summarized.
"""
import os, sys
os.environ.setdefault("AWS_REGION", "us-west-2")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "agent"))
import agent  # noqa: E402

FIX = os.path.join(HERE, "..", "fixtures")
contract = open(os.path.join(FIX, "msa_contract.md")).read()
STORED = [{"doc_id": "c1", "name": "msa_contract.md", "type": "text", "pages": None,
           "tokens": agent.att.estimate_tokens(contract), "text": contract,
           "card": "Master Services Agreement between Northwind Analytics (vendor) and Contoso Retail (customer): "
                   "fees and 45-day payment, 36-month term with auto-renewal, termination, data protection, "
                   "liability cap of 3 months' fees, indemnification, Delaware law."}]
DOC_HISTORY = [
    {"role": "user", "text": "Summarize the key risks in this agreement for us as the customer.\n\n"
                             "[Attached: msa_contract.md · ~1K tokens]"},
    {"role": "assistant", "text": "Key customer risks: (1) Vendor can terminate for convenience on 30 days' notice while "
                                  "the customer cannot; (2) liability is capped at 3 months of fees; (3) sub-processors "
                                  "may be added without notice; (4) breach notification within 10 business days; "
                                  "(5) one-sided indemnity covering only IP claims."},
]
TEXT_HISTORY = [
    {"role": "user", "text": "Design a multi-region active-active architecture for a payments API with RPO zero."},
    {"role": "assistant", "text": "Use regional cells behind Route 53 latency routing, Aurora Global Database with "
                                  "write forwarding, idempotency keys, and a saga pattern for cross-region consistency..."},
]
invoice = open(os.path.join(FIX, "invoice_cloud.txt")).read()
INVOICE = [{"doc_id": "i1", "name": "invoice_cloud.txt", "type": "text", "pages": None,
            "tokens": agent.att.estimate_tokens(invoice), "text": invoice,
            "card": "Cloud services invoice FCS-2026-04417 (Fabrikam → Contoso), Sept 2026: compute, database "
                    "storage, data transfer, support, object storage; SLA credit; tax; total due; net 30."}]
INVOICE_HISTORY = [
    {"role": "user", "text": "Summarize this invoice.\n\n[Attached: invoice_cloud.txt · ~1K tokens]"},
    {"role": "assistant", "text": "Fabrikam Cloud Services invoice for September 2026: five line items (compute, "
                                  "database storage, data transfer, premium support, object storage), an SLA credit, "
                                  "and 8.25% tax on taxable items. Payment due Oct 30, net 30."},
]
TRANSFORM_HISTORY = [
    {"role": "user", "text": "Convert this agreement into slides for a pptx presentation.\n\n"
                             "[Attached: msa_contract.md · ~1K tokens]"},
    {"role": "assistant", "text": "Slide 1: Master Services Agreement overview... Slide 2: Fees and payment... "
                                  "Slide 3: Term and termination... (12 slides). Would you like the python-pptx "
                                  "script, a condensed version, or a design suggestion?"},
]
BUG_HISTORY = [
    {"role": "user", "text": "Our Go service deadlocks under load: a worker pool reads from a channel while holding "
                             "a sync.RWMutex read lock, and a config reloader takes the write lock and then sends on "
                             "the same channel. Goroutine dumps show both blocked. Here is the code: ..."},
    {"role": "assistant", "text": "This is a lock-ordering deadlock: the reloader holds the write lock while blocking "
                                  "on the channel send, and workers hold read locks while waiting to receive..."},
]
SCENARIOS = [
    ("doc → unrelated: healthy eating (reported)", DOC_HISTORY, STORED, "what should I eat to stay healthy?"),
    ("doc → unrelated: capital", DOC_HISTORY, STORED, "What is the capital of Japan?"),
    ("doc → related follow-up", DOC_HISTORY, STORED, "What does the agreement say about payment terms?"),
    ("doc → thanks", DOC_HISTORY, STORED, "thanks!"),
    ("hard text → unrelated simple", TEXT_HISTORY, [], "what should I eat to stay healthy?"),
    ("hard text → real follow-up", TEXT_HISTORY, [], "go deeper on the idempotency part"),
    ("transform → no-work reply (reported)", TRANSFORM_HISTORY, STORED, "No. Ok thanks"),
    ("invoice → quick lookup (must stay judged)", INVOICE_HISTORY, INVOICE, "what's the total due?"),
    ("doc → explain a concept from the doc", DOC_HISTORY, STORED, "explain the liability cap from the doc"),
    ("hard bug → 'fix it' (must stay high)", BUG_HISTORY, [], "fix it"),
]

calls = {}
_classify, _judge = agent.classify, agent.judge
def classify_spy(p, doc_mode=False):
    r = _classify(p, doc_mode)
    calls.setdefault("classify", []).append(("in-context" if "Conversation so far" in p else "raw", r["verdict"]))
    return r
def judge_spy(prompt, cand, documents=None, doc_task=None):
    r = _judge(prompt, cand, documents, doc_task)
    calls.setdefault("judge", []).append(("with-history" if "Conversation so far" in prompt else "question-only",
                                          r["verdict"]))
    return r
agent.classify, agent.judge = classify_spy, judge_spy

import contextlib, io  # noqa: E402
RUNS = int(sys.argv[1]) if len(sys.argv) > 1 else 3
summary = []
for title, history, stored, prompt in SCENARIOS:
    print(f"\n=== {title}\n    prompt: {prompt!r}")
    outcomes = []
    for run in range(1, RUNS + 1):
        calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            events = list(agent.route_events(prompt, history, [], stored))
        meta = next(e for e in events if e["type"] == "meta")
        done = next(e for e in events if e["type"] == "done")
        flags = " ".join(f"{k}:{v['score']}{'H' if v['needs_history'] else ''}{'T' if v['topic_changed'] else ''}"
                         for k, v in calls.get("classify", []) if v)
        judges = ", ".join(f"{v and v['score']}" for _, v in calls.get("judge", []))
        path = " → ".join(meta["escalation_path"])
        outcomes.append((path, done["cost"]))
        print(f"    run {run}: {path} | classify {flags} | judge [{judges}] | docs {meta.get('doc_context')} "
              f"| ${done['cost']}")
        for _, v in calls.get("judge", []):
            if v and v["score"] < 0.7:
                print(f"           rejected: {v['reason'][:150]}")
    avg = sum(c for _, c in outcomes) / len(outcomes)
    summary.append((title, [p for p, _ in outcomes], avg))

print("\n=== Summary (per scenario: answering paths across runs, average cost)")
for title, paths, avg in summary:
    print(f"  {title:45s} ${avg:.4f}  | " + " ; ".join(paths))
