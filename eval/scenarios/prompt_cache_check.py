"""Live check for E14 (real Bedrock calls, nothing deployed): each tier model accepts the cache
point on the answer call, the next follow-up reads the prior conversation from the cache, and
the per-turn cost reflects it. Uses the same answer path as the router (agent._answer_agent).

Run from router-service/:  .venv/bin/python eval/scenarios/prompt_cache_check.py
Cost: a few cents (two short answers per model on a ~3K-token conversation).
"""
import os, sys, time
os.environ.setdefault("AWS_REGION", "us-west-2")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "..", "agent"))
import agent  # noqa: E402

# A conversation long enough to pass every tier model's minimum cacheable prefix (≤ 1,024 tokens).
FILLER = " ".join(f"Point {i}: the service keeps an audit log of every configuration change." for i in range(160))
HISTORY = [
    {"role": "user", "text": "Here are our platform notes. " + FILLER},
    {"role": "assistant", "text": "Thanks — I have the notes on the audit log and configuration changes."},
]


def turn(model_id, history, prompt):
    a = agent.answer_buffered(prompt, model_id, history)
    cfg = next(t for t in agent.MODEL_TIERS.values() if t["model_id"] == model_id)
    cr, cw = a.get("cache_read", 0), a.get("cache_write", 0)
    cost = agent.estimate_cost(a["in"], a["out"], cfg, cr, cw)
    return a, cr, cw, cost, agent.estimate_cost(a["in"], a["out"], cfg)


ok = True
for tier, cfg in agent.MODEL_TIERS.items():
    mid = cfg["model_id"]
    print(f"\n== Tier {tier}: {cfg['label']} ({mid})")
    h = list(HISTORY)
    for n, q in enumerate(["In one sentence, what do the notes say is logged?",
                           "In one sentence, why does that matter?"], start=1):
        t0 = time.time()
        a, cr, cw, cost, uncached = turn(mid, h, q)
        print(f"  turn {n}: in={a['in']} (cache read {cr}, write {cw}) out={a['out']} "
              f"cost=${cost:.6f} (uncached ${uncached:.6f}) {time.time() - t0:.1f}s")
        h = h + [{"role": "user", "text": q}, {"role": "assistant", "text": a["text"]}]
    if not cr:
        ok = False
        print("  !! second turn read nothing from the cache")
print("\nRESULT:", "PASS — every tier model cached and re-read the conversation" if ok else "CHECK — see above")
