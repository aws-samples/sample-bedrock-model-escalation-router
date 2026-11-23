"""Detailed traffic-evaluation report (E12) — every data point we have, so a summary can be written
from it and assumptions can be checked against evidence.

Inputs (from run_eval.traffic_eval): the E11 per-turn records of real sessions in a window, and the
AgentCore Evaluations results (per-trace scores + judge explanations). Output: Markdown (rendered to
HTML by run_eval.md_to_html). Pure functions; no AWS calls.
"""

from __future__ import annotations

import collections
import statistics

AGENTCORE_MIN_GOOD = 0.8   # "good" bucket threshold for judge scores
TRIVIAL_MAX = 1            # difficulty score at or below which a turn counts as trivial (greetings, thanks)
ROUTER_JUDGE_BAR = 0.7     # the router's own acceptance threshold (config CONFIDENCE_THRESHOLD default)


# --- small helpers --------------------------------------------------------------------------------
def _num(v):
    return float(v) if isinstance(v, (int, float)) else None


def _vals(rows, key):
    return [x for x in (_num(r.get(key)) for r in rows) if x is not None]


def _pctl(vals, p):
    vals = sorted(vals)
    return vals[min(len(vals) - 1, int(round(p / 100 * (len(vals) - 1))))] if vals else None


def _avg(vals):
    return sum(vals) / len(vals) if vals else None


def _pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "—"


def _usd(v, digits=4):
    return "—" if v is None else f"${v:,.{digits}f}"


def _sec(ms):
    return "—" if ms is None else f"{ms / 1000:.1f}s"


def _f2(v):
    return "—" if v is None else f"{v:.2f}"


def _bar(frac, width=20):
    n = max(0, min(width, round((frac or 0) * width)))
    return "█" * n + "·" * (width - n)


def _short(text, n=8):
    return (text or "")[:n] + ("…" if text and len(text) > n else "")


def _who(actor, names):
    """Email resolved at report time (run_eval.resolve_user_names), else the id prefix."""
    return (names or {}).get(actor) or _short(actor)


def _table(head, rows):
    out = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    out += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return out


def _d(v):
    return "—" if v is None else (f"{v:g}" if isinstance(v, (int, float)) else str(v))


def _escalated(r):
    return (r.get("escalations") or 0) > 0


def _path(r):
    if not r.get("start_model") or not r.get("final_model"):
        return "—"
    return r["start_model"] if r["start_model"] == r["final_model"] else f"{r['start_model']} → {r['final_model']}"


# --- per-turn quality join ------------------------------------------------------------------------
def attach_quality(result: dict) -> list:
    """Each turn + its AgentCore scores/explanations (matched by trace id). Returns enriched copies."""
    per = ((result.get("quality") or {}).get("per_session")) or {}
    rows = []
    for t in result["turns"]:
        r = dict(t)
        res = per.get(t.get("session_id")) or {}
        tid = t.get("trace_id")
        scores = (res.get("by_trace") or {}).get(tid) or {}
        why = (res.get("explain") or {}).get(tid) or {}
        r["correctness"] = _num(scores.get("Builtin.Correctness"))
        r["helpfulness"] = _num(scores.get("Builtin.Helpfulness"))
        r["why_correctness"] = why.get("Builtin.Correctness", "")
        r["why_helpfulness"] = why.get("Builtin.Helpfulness", "")
        r["evaluated"] = bool(scores)
        r["trivial"] = (_num(t.get("score")) is not None and t["score"] <= TRIVIAL_MAX)
        rows.append(r)
    return rows


def _quality_cells(rows):
    c, h = _vals(rows, "correctness"), _vals(rows, "helpfulness")
    return [len(c), _f2(_avg(c)), _f2(statistics.median(c)) if c else "—", _pct(sum(x >= AGENTCORE_MIN_GOOD for x in c), len(c)),
            _f2(_avg(h)), _pct(sum(x >= AGENTCORE_MIN_GOOD for x in h), len(h))]


QUALITY_HEAD = ["Evaluated", "Correctness avg", "Correctness median", f"Correct ≥{AGENTCORE_MIN_GOOD}",
                "Helpfulness avg", f"Helpful ≥{AGENTCORE_MIN_GOOD}"]


# --- report ---------------------------------------------------------------------------------------
def build(result: dict) -> str:
    rows = attach_quality(result)
    names = result.get("user_names") or {}
    n = len(rows)
    q = result.get("quality") or {}
    L = [f"# Traffic evaluation — {result['run_id']}", "",
         f"Runtime `{result['runtime_id']}` · {result['region']} · window {result['window_start'][:16]}Z → "
         f"{result['window_end'][:16]}Z", "",
         "Real sessions only (benchmark and deploy smoke-test sessions excluded). Evaluated offline from traces — "
         "nothing was sent to the router. **Internal:** judge explanations below paraphrase user requests.", ""]
    if not n:
        return "\n".join(L + ["*No real sessions in this window.*"]) + "\n"

    users = collections.Counter(r["actor_id"] for r in rows)
    sessions = collections.Counter(r["session_id"] for r in rows)
    cost, top = sum(_vals(rows, "cost")), sum(_vals(rows, "cost_if_top_tier"))
    evaluated = [r for r in rows if r["evaluated"]]

    # 1. Overview
    L += ["## 1. Overview", ""]
    L += _table(["Measure", "Value"], [
        ["Users", len(users)], ["Sessions", f"{len(sessions)}" + (
            f" (random sample of {result['sessions_in_window']} in the window)" if len(result["sessions"]) < result.get(
                "sessions_in_window", 0) else "")],
        ["Turns (requests)", n],
        ["Turns per session", f"avg {n / len(sessions):.1f} · max {max(sessions.values())}"],
        ["Turns per user", f"avg {n / len(users):.1f} · max {max(users.values())}"],
        ["Turns evaluated by AgentCore", f"{len(evaluated)} of {n}"],
        ["Batch evaluation", f"`{q.get('batch_evaluation_id', '—')}` · {q.get('status', 'not run')}"],
    ])

    # 2. Cost
    costs = _vals(rows, "cost")
    per_req = cost / n
    L += ["", "## 2. Cost", ""]
    L += _table(["Measure", "Value"], [
        ["Total spend (actual)", _usd(cost)],
        ["Estimated spend if every answer came from the top tier", _usd(top)],
        ["Estimated savings", f"{_usd(top - cost)} ({_pct(top - cost, top)})"],
        ["Cost per request", f"avg {_usd(per_req)} · median {_usd(_pctl(costs, 50))} · p90 {_usd(_pctl(costs, 90))} · "
                             f"max {_usd(max(costs) if costs else None)}"],
        ["Cost per 1,000 requests", f"{_usd(1000 * per_req, 2)} routed vs. {_usd(1000 * top / n, 2)} all top tier"],
    ])
    vols = result.get("volumes") or [1_000_000, 10_000_000]
    L += ["", "**Projection at enterprise volume** (this window's average cost per request × volume; estimate)", ""]
    L += _table(["Requests / month", "Routed / month", "All top tier / month", "Savings / month", "Savings / year"],
                [[f"{v:,}", _usd(v * per_req, 0), _usd(v * top / n, 0), _usd(v * (top - cost) / n, 0),
                  _usd(12 * v * (top - cost) / n, 0)] for v in vols])

    by_model = collections.defaultdict(list)
    for r in rows:
        by_model[r.get("final_model") or "—"].append(r)
    L += ["", "**Cost by answering model**", ""]
    L += _table(["Answering model", "Turns", "Share of turns", "Cost", "Share of cost", "", "Avg cost / turn"],
                [[m, len(rs), _pct(len(rs), n), _usd(sum(_vals(rs, "cost"))), _pct(sum(_vals(rs, "cost")), cost),
                  _bar(sum(_vals(rs, "cost")) / cost if cost else 0), _usd(_avg(_vals(rs, "cost")))]
                 for m, rs in sorted(by_model.items(), key=lambda kv: -sum(_vals(kv[1], "cost")))])

    esc = [r for r in rows if _escalated(r)]
    direct = [r for r in rows if not _escalated(r)]
    L += ["", "**Escalated vs. direct turns** (escalated = the router's judge rejected a cheaper answer and a "
              "stronger model answered again; the rejected attempts are paid for)", ""]
    L += _table(["", "Turns", "Share of turns", "Cost", "Share of cost", "Avg cost / turn"],
                [[name, len(rs), _pct(len(rs), n), _usd(sum(_vals(rs, "cost"))), _pct(sum(_vals(rs, "cost")), cost),
                  _usd(_avg(_vals(rs, "cost")))] for name, rs in (("Escalated", esc), ("Direct", direct))])
    paths = collections.defaultdict(list)
    for r in rows:
        paths[_path(r)].append(r)
    L += ["", "**Routing paths** (start → answering model)", ""]
    L += _table(["Path", "Turns", "Cost", "Share of cost"],
                [[pth, len(rs), _usd(sum(_vals(rs, "cost"))), _pct(sum(_vals(rs, "cost")), cost)]
                 for pth, rs in sorted(paths.items(), key=lambda kv: -sum(_vals(kv[1], "cost")))])

    top_turns = sorted(rows, key=lambda r: -(_num(r.get("cost")) or 0))[:10]
    L += ["", "**Most expensive turns**", ""]
    L += _table(["Time (UTC)", "User", "Path", "Difficulty", "Task", "Cost", "Share", "Latency", "Router judge",
                 "Correctness", "Helpfulness"],
                [[(r.get("timestamp") or "")[5:16], _who(r.get("actor_id"), names), _path(r), _d(r.get("score")),
                  r.get("doc_task") or "", _usd(r.get("cost")), _pct(r.get("cost") or 0, cost), _sec(r.get("latency_ms")),
                  ", ".join(f"{x:.2f}" for x in r.get("judge_scores") or []) or "—",
                  _f2(r["correctness"]), _f2(r["helpfulness"])] for r in top_turns])
    inp, out = _vals(rows, "input_tokens"), _vals(rows, "output_tokens")
    L += ["", "**Tokens** (all model calls in the turn: classifier, answer attempts, judge, doc card)", ""]
    L += _table(["", "Total", "Avg / turn", "Median / turn", "p90 / turn"],
                [["Input", f"{sum(inp):,.0f}", f"{_avg(inp) or 0:,.0f}", f"{_pctl(inp, 50) or 0:,.0f}", f"{_pctl(inp, 90) or 0:,.0f}"],
                 ["Output", f"{sum(out):,.0f}", f"{_avg(out) or 0:,.0f}", f"{_pctl(out, 50) or 0:,.0f}", f"{_pctl(out, 90) or 0:,.0f}"]])
    cread, cwrite = sum(_vals(rows, "cache_read_tokens")), sum(_vals(rows, "cache_write_tokens"))
    if cread or cwrite:  # E14: shown once the prompt cache is in use
        L += ["", f"Prompt cache (answer calls; part of input): **{cread:,.0f}** tokens read from the cache "
                  f"({_pct(cread, sum(inp))} of all input), {cwrite:,.0f} written."]

    # 3. Routing
    L += ["", "## 3. Routing", ""]
    start_mix = collections.Counter(r.get("start_model") or "—" for r in rows)
    final_mix = collections.Counter(r.get("final_model") or "—" for r in rows)
    models = sorted(set(start_mix) | set(final_mix))
    L += _table(["Model", "Started on", "Answered by"],
                [[m, f"{start_mix[m]} ({_pct(start_mix[m], n)})", f"{final_mix[m]} ({_pct(final_mix[m], n)})"] for m in models])
    hist = collections.Counter(int(r["score"]) for r in rows if _num(r.get("score")) is not None)
    if hist:
        L += ["", "**Difficulty score distribution** (classifier, 0–10; 0–3 → Tier 1, 4–6 → Tier 2, 7–10 → Tier 3)", ""]
        L += _table(["Score", "Turns", ""], [[k, hist[k], _bar(hist[k] / n)] for k in range(11) if hist[k]])
    tasks = collections.Counter(r.get("doc_task") for r in rows if r.get("doc_task"))
    doc_turns = [r for r in rows if r.get("doc_task")]
    L.append("")
    L += _table(["Measure", "Value"], [
        ["Escalated after the router's judge", f"{len(esc)} of {n} ({_pct(len(esc), n)})"],
        ["Re-rated in context (follow-ups)", f"{sum(bool(r.get('reclassified')) for r in rows)} of {n}"],
        ["Turns in sessions with documents", f"{len(doc_turns)} · task mix: " + (
            ", ".join(f"{k} {v}" for k, v in tasks.most_common()) or "—")],
        ["Documents sent in full / as summary cards (turn-documents)",
         f"{sum(int(r.get('docs_full') or 0) for r in rows)} / {sum(int(r.get('docs_cards') or 0) for r in rows)}"],
        ["New attachments", f"{sum(int(r.get('attachments') or 0) for r in rows)} file(s), "
                            f"~{sum(int(r.get('attachment_tokens') or 0) for r in rows):,} tokens"],
        ["Classifier fail-open · judge fail-open", f"{sum(int(r.get('classifier_failopen') or 0) for r in rows)} · "
                                                    f"{sum(int(r.get('judge_failopen') or 0) for r in rows)}"],
        ["Generation errors · Memory errors · cost-cap hits",
         f"{sum(int(r.get('generation_error') or 0) for r in rows)} · {sum(int(r.get('memory_errors') or 0) for r in rows)} · "
         f"{sum(int(r.get('budget_cap_hit') or 0) for r in rows)}"],
    ])

    # 4. Latency
    L += ["", "## 4. Response time", ""]
    def lat_row(name, rs):
        v = _vals(rs, "latency_ms")
        return [name, len(v), _sec(_pctl(v, 50)), _sec(_pctl(v, 90)), _sec(max(v) if v else None)]
    L += _table(["", "Turns", "Median", "p90", "Max"],
                [lat_row("All turns", rows), lat_row("Direct", direct), lat_row("Escalated", esc)]
                + [lat_row(f"Answered by {m}", rs) for m, rs in sorted(by_model.items())])

    # 5. Quality
    L += ["", "## 5. Answer quality (AgentCore Evaluations, LLM-as-a-Judge)", ""]
    if not evaluated:
        L.append("*No turns were evaluated.*" if q else "*Not evaluated.*")
    else:
        subst = [r for r in evaluated if not r["trivial"]]
        trivial = [r for r in evaluated if r["trivial"]]
        L += ["Scores are 0–1 per turn. **Substantive** turns exclude trivial ones (difficulty ≤ "
              f"{TRIVIAL_MAX}: greetings, thanks), whose replies the judges often score 0.5 for having nothing to do.", ""]
        L += _table(["Turns"] + QUALITY_HEAD, [["All evaluated"] + _quality_cells(evaluated),
                                               ["Substantive"] + _quality_cells(subst),
                                               ["Trivial"] + _quality_cells(trivial)])
        L += ["", "**Substantive turns by answering model** (does quality hold on cheaper models?)", ""]
        bm = collections.defaultdict(list)
        for r in subst:
            bm[r.get("final_model") or "—"].append(r)
        L += _table(["Answering model"] + QUALITY_HEAD, [[m] + _quality_cells(rs) for m, rs in sorted(bm.items())])
        L += ["", "**Substantive turns: escalated vs. direct**", ""]
        L += _table([""] + QUALITY_HEAD, [["Direct"] + _quality_cells([r for r in subst if not _escalated(r)]),
                                          ["Escalated"] + _quality_cells([r for r in subst if _escalated(r)])])
        bt = collections.defaultdict(list)
        for r in subst:
            bt[r.get("doc_task") or "no document"].append(r)
        L += ["", "**Substantive turns by task**", ""]
        L += _table(["Task"] + QUALITY_HEAD, [[k] + _quality_cells(rs) for k, rs in sorted(bt.items())])
        for ev, key in (("Correctness", "correctness"), ("Helpfulness", "helpfulness")):
            v = _vals(evaluated, key)
            buckets = [("≥ 0.8", sum(x >= 0.8 for x in v)), ("0.5 – 0.79", sum(0.5 <= x < 0.8 for x in v)),
                       ("< 0.5", sum(x < 0.5 for x in v))]
            L += ["", f"**{ev} distribution** (all evaluated turns)", ""]
            L += _table(["Score", "Turns", ""], [[b, c, _bar(c / len(v) if v else 0)] for b, c in buckets])

        # Router judge vs AgentCore judge. On a direct turn the router's judge graded the answer the user got;
        # on an escalated turn it graded (and rejected) the cheaper attempt(s) — the final top-tier answer is
        # not judged by the router.
        direct_judged = [r for r in evaluated if r.get("judge_scores") and not _escalated(r)]
        esc_eval = [r for r in esc if r["evaluated"]]
        if direct_judged or esc_eval:
            agree = sum(((r["judge_scores"][-1] >= ROUTER_JUDGE_BAR) == ((r["correctness"] or 0) >= ROUTER_JUDGE_BAR))
                        for r in direct_judged)
            rejected = [x for r in esc for x in (r.get("judge_scores") or []) if x < ROUTER_JUDGE_BAR]
            L += ["", "**Router judge vs. AgentCore judge** (the router's judge decides escalation)", ""]
            L += _table(["Measure", "Value"], [
                ["Direct turns graded by both judges", len(direct_judged)],
                [f"…where both agree (both ≥ {ROUTER_JUDGE_BAR} or both below)",
                 f"{agree} of {len(direct_judged)} ({_pct(agree, len(direct_judged))})" if direct_judged else "—"],
                ["Escalated turns", f"{len(esc)} (cost {_usd(sum(_vals(esc, 'cost')))}, {_pct(sum(_vals(esc, 'cost')), cost)} of spend)"],
                ["…whose final answer AgentCore rated correct (≥ 0.8)",
                 f"{sum((r['correctness'] or 0) >= AGENTCORE_MIN_GOOD for r in esc_eval)} of {len(esc_eval)}"],
                ["Router judge scores that rejected the cheaper attempt",
                 ", ".join(f"{x:.2f}" for x in rejected) or "—"],
            ])
            L += ["", "*The rejected (cheaper) attempts are not evaluated by AgentCore, so whether they were good "
                      "enough is not measured here — evaluating them would show whether escalations were needed.*"]

        low = sorted([r for r in subst if (r["correctness"] or 1) < 0.8 or (r["helpfulness"] or 1) < 0.8],
                     key=lambda r: ((r["correctness"] or 0) + (r["helpfulness"] or 0)))[:10]
        if low:
            L += ["", "**Lowest-scoring substantive turns — why** (judge explanations)", ""]
            L += _table(["Time (UTC)", "Path", "Task", "Correctness", "Helpfulness", "Judge explanation"],
                        [[(r.get("timestamp") or "")[5:16], _path(r), r.get("doc_task") or "", _f2(r["correctness"]),
                          _f2(r["helpfulness"]),
                          (r["why_correctness"] if (r["correctness"] or 1) <= (r["helpfulness"] or 1) else r["why_helpfulness"])
                          .replace("|", "/")[:260]] for r in low])

    per = q.get("per_session") or {}
    failed = [(sid, res["errors"][0]) for sid, res in per.items() if res.get("errors")]
    not_eval = [r for r in rows if not r["evaluated"]]
    if not_eval or failed:
        L += ["", f"**Not evaluated:** {len(not_eval)} turn(s)", ""]
        if failed:
            L += _table(["Session", "Reason"], [[_short(sid), msg.replace("|", "/")[:200]] for sid, msg in failed])

    # 6. Users and sessions
    L += ["", "## 6. Users and sessions", ""]
    def group_row(name, rs):
        c = _vals([r for r in rs if r["evaluated"] and not r["trivial"]], "correctness")
        tok = sum(_vals(rs, "input_tokens")) + sum(_vals(rs, "output_tokens"))
        return [name, len({r["session_id"] for r in rs}), len(rs), f"{tok:,.0f}", _usd(sum(_vals(rs, "cost"))),
                _pct(sum(_vals(rs, "cost")), cost), sum(_escalated(r) for r in rs), _f2(_avg(c))]
    by_user = collections.defaultdict(list)
    for r in rows:
        by_user[r["actor_id"]].append(r)
    L += _table(["User", "Sessions", "Turns", "Tokens", "Cost", "Share of cost", "Escalations", "Correctness (subst.)"],
                [group_row(_who(u, names), rs) for u, rs in sorted(by_user.items(), key=lambda kv: -sum(_vals(kv[1], "cost")))])
    by_sess = collections.defaultdict(list)
    for r in rows:
        by_sess[r["session_id"]].append(r)
    L += ["", "**Sessions** (most expensive first)", ""]
    L += _table(["Session", "User", "Turns", "Tokens", "Cost", "Share of cost", "Escalations", "Correctness (subst.)"],
                [[_short(sid), _who(rs[0]["actor_id"], names)] + group_row("", rs)[2:]
                 for sid, rs in sorted(by_sess.items(), key=lambda kv: -sum(_vals(kv[1], "cost")))[:25]])

    # 7. All turns
    L += ["", "## 7. All turns", ""]
    L += _table(["Time (UTC)", "Session", "Path", "Difficulty", "Re-rated", "Task", "Docs full/cards", "Cost",
                 "Est. top tier", "Tokens in/out", "Latency", "Router judge", "Correctness", "Helpfulness"],
                [[(r.get("timestamp") or "")[5:19], _short(r.get("session_id")), _path(r), _d(r.get("score")),
                  "yes" if r.get("reclassified") else "", r.get("doc_task") or "",
                  f"{r.get('docs_full') or 0}/{r.get('docs_cards') or 0}" if r.get("doc_task") else "",
                  _usd(r.get("cost")), _usd(r.get("cost_if_top_tier")),
                  f"{int(r.get('input_tokens') or 0):,}/{int(r.get('output_tokens') or 0):,}", _sec(r.get("latency_ms")),
                  ", ".join(f"{x:.2f}" for x in r.get("judge_scores") or []) or "—",
                  _f2(r["correctness"]), _f2(r["helpfulness"])] for r in rows])

    # 8. Method
    L += ["", "## 8. Method and assumptions", "",
          "- **Actual cost** = every model call in a turn (classifier, each answer attempt including rejected ones, "
          "judge, document card): Bedrock-reported tokens × the per-1K prices in `agent/config.py` (list prices; "
          "prompt-cache tokens at the cache rates there; no discounts or batch pricing). Model tokens only — "
          "Runtime, Memory, CloudWatch, and evaluation "
          "costs are not included.",
          "- **Estimated top-tier cost** = the final answer's tokens priced at the top tier, with no classifier or "
          "judge. An estimate: a different model would write a different-length answer. A measured comparison needs "
          "the \"routing off\" A/B arm (E12 phase 3).",
          "- **Projections** scale this window's average cost per request; a different traffic mix changes them.",
          "- **Quality** = AgentCore Evaluations built-in judges (`Builtin.Correctness`, `Builtin.Helpfulness`), "
          "scored per turn from traces, no ground truth. Turns are matched to their answering model by trace id. "
          "Sample sizes (n) are shown — small n means low confidence.",
          f"- **Trivial turns** = difficulty score ≤ {TRIVIAL_MAX}; reported separately because judges score "
          "replies to greetings/thanks low for having nothing to do.",
          "- **Escalation** = the router's judge (helper model) scored a cheaper answer below its threshold, so a "
          "stronger model answered again; the rejected attempt is paid for and not shown to the user."]
    return "\n".join(L) + "\n"
