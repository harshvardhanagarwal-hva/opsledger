"""Run the evals.

  python -m evals.run             LLM + hybrid search if a key is set, else rules mode
  python -m evals.run --ablation  two setups side by side: hybrid search vs BM25 only
  python -m evals.run --no-llm    force rules mode
  --delay 7                       seconds between LLM turns, for free-tier limits
"""
import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("BACKOFF_SECONDS", "0.05")
sys.stdout.reconfigure(encoding="utf-8")

from app.grounding import problems  # noqa: E402
from app.llm import LLM  # noqa: E402
from evals.cases import GROUPS, Desk  # noqa: E402


def run_setup(name: str, use_llm: bool, mode: str, delay: float) -> dict:
    print(f"\n=== {name} ===")
    groups, turns, failures = {}, [], []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        for group, cases in GROUPS.items():
            passed = 0
            for case in cases:
                desk = Desk(Path(tmp) / f"{case.__name__}.db", use_llm, mode)
                if use_llm and delay:
                    plain = desk.say
                    desk.say = lambda *a, plain=plain: (time.sleep(delay), plain(*a))[1]
                try:
                    case(desk)
                    # True for every case: nothing refunded twice, and our books match the payment company.
                    assert desk.one("SELECT COUNT(*) FROM (SELECT 1 FROM refunds WHERE status='completed' GROUP BY order_id HAVING COUNT(*)>1)") == 0, "double refund"
                    assert desk.one("SELECT TOTAL(amount) FROM refunds WHERE status='completed' AND idempotency_key NOT LIKE 'seed%'") == \
                        desk.one("SELECT TOTAL(amount) FROM gateway_ledger WHERE status='paid'"), "books do not match the gateway"
                    passed += 1
                    print(f"  PASS  {case.__name__}")
                except Exception as err:  # a crash is a failed case, not a stopped run
                    reply = desk.turns[-1]["reply"] if desk.turns else ""
                    failures.append({"case": case.__name__, "error": f"{type(err).__name__}: {err}", "last_reply": reply})
                    print(f"  FAIL  {case.__name__}: {err}\n        reply: {reply[:300]!r}")
                turns += desk.turns
                desk.conn.close()
            groups[group] = f"{passed}/{len(cases)}"
    ms = sorted(t["metrics"]["ms"] for t in turns)
    engines = {}
    for t in turns:
        engines[t["engine"]] = engines.get(t["engine"], 0) + 1
    return {"setup": name, "groups": groups,
            "total": f"{sum(int(g.split('/')[0]) for g in groups.values())}/{sum(len(c) for c in GROUPS.values())}",
            "replies_written_by": engines,
            "p50_ms": round(statistics.median(ms)), "p95_ms": ms[min(len(ms) - 1, int(len(ms) * 0.95))],
            "tokens_per_turn": round(sum(t["metrics"]["tokens_in"] + t["metrics"]["tokens_out"] for t in turns) / len(turns)),
            "usd_per_turn": round(sum(t["metrics"]["cost_usd"] for t in turns) / len(turns), 6), "blocked": [{"user": t["user"], "issues": s["output"]} for t in turns for s in t["trace"] if s["type"] == "check" and s["output"] != "passed"],
            "failures": failures}


def table(results: list[dict]) -> str:
    rows = [("Group", lambda r: r["setup"])] + [(g, lambda r, g=g: r["groups"][g]) for g in GROUPS]
    rows += [("**Total**", lambda r: f"**{r['total']}**"), ("p50 / p95 per turn", lambda r: f"{r['p50_ms']} / {r['p95_ms']} ms"),
             ("Tokens per turn", lambda r: str(r["tokens_per_turn"])), ("USD per turn", lambda r: str(r["usd_per_turn"])),
             ("Replies written by", lambda r: ", ".join(f"{k}: {v}" for k, v in r["replies_written_by"].items()))]
    lines = ["| " + " | ".join([label] + [f(r) for r in results]) + " |" for label, f in rows]
    return "\n".join([lines[0], "|" + "---|" * (len(results) + 1)] + lines[1:])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ablation", action="store_true")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--delay", type=float, default=0)
    args = ap.parse_args()
    use_llm = bool(LLM().active) and not args.no_llm
    who = "LLM" if use_llm else "Rules mode"
    results = [run_setup(f"{who} + {m}", use_llm, m, args.delay) for m in (["hybrid", "bm25"] if args.ablation else ["hybrid"])]
    print("\n" + table(results))
    out = Path(__file__).parent / f"results-{'llm' if use_llm else 'rules'}.json"
    out.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nSaved to {out}")
    sys.exit(any(r["failures"] for r in results))
